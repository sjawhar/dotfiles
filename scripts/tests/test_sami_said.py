#!/usr/bin/env python3
"""scripts/sami-said: what a person typed into omp sessions, and nothing omp or an agent injected
into the user role. Fixtures are an omp agent directory shaped as omp writes it: session files
(sessions/<cwd>/<time>_<id>.jsonl, line 1 a padded title entry, line 2 the session header, then
entries with a top-level ISO timestamp), the terminal's prompt history (history.db, the `history`
table omp creates), a subagent file below a session, and a shake log. Entry shapes are copied from
real sessions of 2026-10-27/28; ids and texts are invented. --dispatch runs against a local fake of
Dispatch's routes: GET /api/v2/issues (three pages, by limit and offset), /api/v2/issues/<key>/events,
/api/v2/messages/<id> and the event feed on the GET /ws/live socket, served by a small WebSocket
server of the fake's own. The fake runs dispatch_v2_routes.check on each /api/v2 call, records it,
and answers what production refuses as production does: an undeclared query key with 400
QUERY_KEY_UNKNOWN (dispatch_v2/query-key-unknown.json), a route it does not serve with 404.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import importlib.machinery
import importlib.util
import json
import os
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Container
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dispatch_v2_routes  # noqa: E402 - found through the path above
from dispatch_v2_routes import (  # noqa: E402
    BOUNDS,
    Call,
    Refused,
    absent_header,
    captured_absent,
    cut_refusal,
    inventory_gaps,
    key_unknown,
    left_out,
    page,
    params_of,
    signature,
    signatures,
)

SCRIPT = Path(__file__).parents[1] / "sami-said"
UTC = timezone.utc
T0 = datetime(2026, 10, 28, 2, 0, tzinfo=UTC)
WINDOW = ["--since", "2026-10-28T01:00Z", "--until", "2026-10-28T03:00Z"]
LEAD = "01a15f9c-6bee-7127-b4f1-907ec8d3176d"
HEADLESS = "01a17f2f-e8e2-70d2-94e4-a9e53604d87b"
OLD = "01a14ba2-817c-748e-9cb5-d1ad60308a9c"
LANE = "01a17652-fea6-71e0-843b-0d307be1fe25"
FORK = "01a17147-4a9e-758d-bfaa-58bac7006089"


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def stamp(t: datetime) -> str:
    return t.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def user(t: datetime, text: str, **extra) -> dict:
    message = {"role": "user", "content": [{"type": "text", "text": text}], "attribution": "user",
               "timestamp": int(t.timestamp() * 1000), **extra}
    return {"type": "message", "id": "u1", "parentId": "p", "timestamp": stamp(t), "message": message}


def custom(t: datetime, ctype: str, content: str, **extra) -> dict:
    return {"type": "custom_message", "customType": ctype, "content": content, "display": True,
            "attribution": "agent", "id": "c1", "parentId": "p", "timestamp": stamp(t), **extra}


def assistant(t: datetime, text: str) -> dict:
    return {"type": "message", "id": "a1", "parentId": "p", "timestamp": stamp(t),
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def line(e: dict) -> str:
    """One entry as omp writes it: compact JSON, non-ASCII kept."""
    return json.dumps(e, separators=(",", ":"), ensure_ascii=False) + "\n"


def write_session(path: Path, sid: str, cwd: str, title: str, entries: list[dict], **header) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    head = [{"type": "title", "v": 1, "title": title, "source": "user", "pad": " " * 40},
            {"type": "session", "version": 3, "id": sid, "timestamp": stamp(at(-600)), "cwd": cwd, **header}]
    path.write_text("".join(line(e) for e in head + entries))
    return path


def write_history(root: Path, rows: list[tuple[str, datetime, str]]) -> None:
    con = sqlite3.connect(root / "history.db")
    con.execute("CREATE TABLE history (id INTEGER PRIMARY KEY AUTOINCREMENT, prompt TEXT NOT NULL UNIQUE, "
                "created_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s','now') AS INTEGER)), cwd TEXT, "
                "session_id TEXT, use_count INTEGER NOT NULL DEFAULT 1)")
    for prompt, t, sid in rows:
        con.execute("INSERT INTO history (prompt, created_at, cwd, session_id) VALUES (?, ?, ?, ?)",
                    (prompt, int(t.timestamp()), "/home/sami/src/machcsl-riscv", sid))
    con.commit()
    con.close()


GUIDED = "/guided-goal Get the pilot running on one region, then run it."
TYPED = "Why are we not doing the thing that Raj asked for?"
STEER = "Can't you run things on a different VM?"
LONG_TYPED = "Whatever we build has to be event-based. Go Rust, strongly typed."
SKILL_ARGS = "I'm thinking we should write down our strategy"
AGENT_NOTE = "From the chief of staff, for Sami: this typed message only clears an omp latch."
DRAFT = "i honestly have no idea what this team is working on"
SENT = DRAFT + "\n\nand i dont see why you need 4 agents working on it"
AFTER_FORK = "Keep the fork on the pilot only."
KICKED = "01a1711d-0caf-7740-9b2b-f69dcfeab801"
KICK_RENAME = "/rename 🧹 S1: delete unused grader settings"
KICKOFF = (f'<file name="/mnt/nvme/sami/frac-verify/peers/S1-kickoff.md">\nYou lead slice S1 of the grader stream. '
           f"Set your title first: `tmux send-keys -t \"$TMUX_PANE\" -l '{KICK_RENAME}' && tmux send-keys -t \"$TMUX_PANE\" Enter`. "
           "Then plan S1 under SDD and implement it, and report to the lead over Envoy.\n</file>\n")
ASKED = "https://dispatch.example/issues/INFRA-228/asks/c8943356 please help investigate and fix this."
COACH = "01a16a9e-a90d-7148-95ed-0e9e7839dbd2"
RESUME_NOTE = "From TASKCOACH: you are resumed on Sami's word. Wrap up only, then stop and wait."
PAUSE = "PAUSE-TOGGLE (person or scripted Escape; history.db records the resume time)"
NUDGE = "From TASKCOACH: check your Envoy inbox when you are resumed, nothing else."


class Store:
    """One agent directory holding every case the rules decide."""

    def __init__(self, root: Path):
        self.root = root
        sessions = root / "sessions"
        lead_dir = sessions / "-src-machcsl-riscv"
        self.lead = write_session(lead_dir / f"2026-10-21T17-57-29-198Z_{LEAD}.jsonl", LEAD, "/home/sami/src/machcsl-riscv",
                                  "🎼 ORCH: orchestration lead", [
            user(at(-90), "typed before the window"),
            user(at(1), TYPED),
            user(at(2), TYPED, attribution="agent"),  # a parent relaying Sami's exact words
            user(at(3), "Continue.", synthetic=True),  # the automatic continue, worded as Sami once typed
            user(at(4), STEER, steering=True),
            user(at(5), "I'm getting super excited.", tag="407cb29c-fcc3-406e-8fd8-ecc6d9076ba4"),
            user(at(6), "Someone else's Dispatch message.", tag="99999999-0000-4000-8000-000000000000"),
            user(at(7), "[shaken ~40 tokens — recover: artifact://7 (region 3)]"),
            user(at(8), AGENT_NOTE),
            user(at(9), SENT),
            custom(at(10), "envoy-message", "envoy:\n  to: you\n  from: dispatch\n  dispatch:\n    actor:\n      kind: user\n"),
            custom(at(11), "irc:incoming", "<irc>\nIncoming IRC message from agent `RevertToUpstream`"),
            custom(at(12), "async-result", "<system-notice>\nBackground job bg_1 has completed."),
            custom(at(13), "post-compaction-reminder", "<system-reminder>\nContext was just compacted."),
            custom(at(14), "skill-prompt", "[IMPORTANT: User invoked the \"ce-strategy\" skill]\n# Product Strategy",
                   attribution="user", details={"name": "ce-strategy", "path": "/x/SKILL.md", "args": SKILL_ARGS}),
            {"type": "compaction", "id": "k", "parentId": "p", "timestamp": stamp(at(15)), "summary": "## Goal\nLead the stream"},
            {"type": "message", "id": "d1", "parentId": "p", "timestamp": stamp(at(16)),
             "message": {"role": "developer", "attribution": "agent", "synthetic": True,
                         "content": [{"type": "text", "text": "`/guided-goal`: goal mode\n<rough-goal>\nGet the pilot running"}]}},
            assistant(at(17), "I will do it."),
            user(at(49.97), NUDGE),  # an agent typed into LEAD's pane, but pressed no Escape there
        ])
        shake = lead_dir / f"2026-10-21T17-57-29-198Z_{LEAD}" / "7.shake.log"
        shake.parent.mkdir(parents=True)
        shake.write_text(f"### region 3 (user)\n{LONG_TYPED}\n### region 4 (tool)\nother\n")
        # A scripted session: its launch prompt carries attribution "user" but was never typed.
        write_session(sessions / "--mnt-nvme-sami-tmp-xreview--" / f"2026-10-28T02-00-00-000Z_{HEADLESS}.jsonl", HEADLESS,
                      "/mnt/nvme/sami/tmp/xreview", "", [user(at(20), "You are a standing part architect in a large Lean proof graph.")])
        # A file last written before the window is never opened, even with an entry stamped inside it.
        old = write_session(sessions / "--mnt-nvme-sami-librarian--" / f"2026-10-17T20-51-43-612Z_{OLD}.jsonl", OLD,
                            "/mnt/nvme/sami/librarian", "📚 LIBRAR",
                            [user(at(25), "stale but stamped in the window", tag="0d1b53ba-0000-4000-8000-000000000001")])
        os.utime(old, (at(-120).timestamp(), at(-120).timestamp()))
        # A subagent someone typed into: below its parent's directory, named by agent, not by id.
        lane = lead_dir / f"2026-10-21T17-57-29-198Z_{LEAD}" / "GuardLane.jsonl"
        lane.write_text(line({"type": "session", "version": 3, "id": LANE, "timestamp": stamp(at(-60)),
                              "cwd": "/home/sami/Code/personal/theorem", "title": "🛡️ GuardLane"})
                        + line(user(at(30), "Your brief: check the guard."))
                        + line(user(at(31), "why do you need 4 agents on this?")))
        # A fork of the lead: omp copies the lead's entries, with their own times, into the new file.
        write_session(lead_dir / f"2026-10-28T02-35-00-000Z_{FORK}.jsonl", FORK, "/home/sami/src/machcsl-riscv",
                      "🎼 ORCH: orchestration lead", [
            user(at(1), TYPED),
            user(at(5), "I'm getting super excited.", tag="407cb29c-fcc3-406e-8fd8-ecc6d9076ba4"),
            user(at(36), AFTER_FORK),
        ], timestamp=stamp(at(35)), parentSession=LEAD)
        write_history(root, [
            ("typed before the window", at(-90), LEAD),
            ("Continue.", at(-200), LEAD),
            (TYPED, at(1), LEAD),
            (STEER, at(4), LEAD),
            (LONG_TYPED, at(7), LEAD),
            (AGENT_NOTE, at(8), LEAD),
            (DRAFT, at(8.5), LEAD),
            (SENT, at(9), LEAD),
            (f"/skill:ce-strategy {SKILL_ARGS}", at(14), LEAD),
            (GUIDED, at(16), LEAD),
            ("/btw what are you working on?", at(40), LEAD),
            ("From the coach, from the transcript audit (dispatch://INFRA-167): LANE-E has no issue.", at(41), LEAD),
            ("why do you need 4 agents on this?", at(31), LANE),
            (AFTER_FORK, at(36), FORK),
            (KICK_RENAME, at(45.2), KICKED),
            (ASKED, at(44), KICKED),
            # omp writes /pause when the pause screen closes. Here an agent's script pressed Escape and
            # typed into another session's pane, so nothing ties that Escape to LEAD: the row stays.
            ("/pause", at(50), LEAD),
            (RESUME_NOTE, at(49.95), KICKED),
            (NUDGE, at(49.97), LEAD),
        ])
        # A session an agent started with `omp @kickoff.md`: the kickoff is in no history row, but holds
        # the /rename line the session then typed into its own pane. Then a person re-sends a prompt
        # with a skill in front of it, which only the containment match finds.
        write_session(sessions / "-Code-personal-theorem" / f"2026-10-28T02-44-00-000Z_{KICKED}.jsonl", KICKED,
                      "/home/sami/Code/personal/theorem", "🧹 S1", [
            user(at(45), KICKOFF),
            tool_call(at(45.1), "bash", {"command": f"tmux send-keys -t \"$TMUX_PANE\" -l '{KICK_RENAME}' && tmux send-keys -t \"$TMUX_PANE\" Enter"}),
            user(at(46), f"/skill:systematic-debugging {ASKED}"),
            user(at(49.95), RESUME_NOTE),
        ])
        write_session(sessions / "-src-example-task-repo" / f"2026-10-23T21-15-45-293Z_{COACH}.jsonl", COACH,
                      "/home/sami/src/example-task-repo", "🏋️ TASKCOACH", [
            tool_call(at(49.9), "bash", {"command": f"tmux send-keys -t %29 Escape; sleep 3; tmux send-keys -t %29 -l "
                                                    f"{json.dumps(RESUME_NOTE)}; tmux send-keys -t %29 Enter"}),
            tool_call(at(49.92), "bash", {"command": f"tmux send-keys -t %31 -l {json.dumps(NUDGE)}; tmux send-keys -t %31 Enter"}),
        ])


def run(root: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    # The walk keeps its directory listings in XDG_RUNTIME_DIR: the fixture's own temporary directory.
    return subprocess.run([str(SCRIPT), "--agent-dir", str(root), *WINDOW, *args], capture_output=True, text=True,
                          env={**os.environ, "XDG_RUNTIME_DIR": str(root.parent), **(env or {})}, timeout=60)


def rows(root: Path, *args: str, env: dict | None = None) -> list[dict]:
    done = run(root, "--json", *args, env=env)
    assert done.returncode == 0, done.stderr
    return [json.loads(line) for line in done.stdout.splitlines()]


class TranscriptRules(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name) / "agent"
        Store(cls.root)
        cls.rows = rows(cls.root)
        cls.texts = [r["text"] for r in cls.rows]

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_typed_messages_come_out_oldest_first_with_session_details(self):
        first = self.rows[0]
        self.assertEqual(first["text"], TYPED)
        self.assertEqual(first["source"], "terminal")
        self.assertEqual(first["time"], "2026-10-28T02:01:00Z")
        self.assertEqual(first["session"], LEAD)
        self.assertEqual(first["title"], "🎼 ORCH: orchestration lead")
        self.assertEqual(first["cwd"], "/home/sami/src/machcsl-riscv")
        self.assertEqual([r["time"] for r in self.rows], sorted(r["time"] for r in self.rows))

    def test_exactly_the_typed_messages_each_from_its_source(self):
        self.assertEqual([(r["text"], r["source"]) for r in self.rows], [
            (TYPED, "terminal"),
            (STEER, "terminal"),
            ("I'm getting super excited.", "dispatch-turn"),
            ("Someone else's Dispatch message.", "dispatch-turn"),  # without --dispatch its author is not checked
            (LONG_TYPED, "terminal"),
            (SENT, "terminal"),
            (f"/skill:ce-strategy {SKILL_ARGS}", "terminal"),  # from the skill-prompt entry, not the history fallback
            (GUIDED, "terminal-history"),
            ("why do you need 4 agents on this?", "terminal"),
            (AFTER_FORK, "terminal"),
            ("/btw what are you working on?", "terminal-history"),
            (f"/skill:systematic-debugging {ASKED}", "terminal"),  # found by containment: ASKED is not shown again
            ("/pause", PAUSE),
        ])

    def test_injected_user_role_text_is_left_out(self):
        joined = "\n".join(self.texts)
        for injected in ("Continue.", "envoy:", "<irc>", "Background job", "Context was just compacted",
                         "Product Strategy", "## Goal", "goal mode", "I will do it", "standing part architect", "Your brief"):
            self.assertNotIn(injected, joined)
        self.assertEqual(self.texts.count(TYPED), 1)  # the relay with attribution "agent" is not a second copy

    def test_window_and_mtime_bound_what_is_read(self):
        self.assertNotIn("typed before the window", self.texts)
        self.assertNotIn("stale but stamped in the window", self.texts)  # its file's mtime is before --since

    def test_agents_typing_into_a_pane_are_left_out(self):
        self.assertFalse([t for t in self.texts if t.startswith("From the ")])

    def test_steering_kept_and_marked(self):
        steer = next(r for r in self.rows if r["text"] == STEER)
        self.assertTrue(steer["steering"])

    def test_dispatch_typed_turn_carries_its_message_id(self):
        turn = next(r for r in self.rows if r["text"] == "I'm getting super excited.")
        self.assertEqual(turn["source"], "dispatch-turn")
        self.assertEqual(turn["dispatch_id"], "407cb29c-fcc3-406e-8fd8-ecc6d9076ba4")

    def test_shaken_text_is_restored_before_the_history_check(self):
        shaken = next(r for r in self.rows if r["text"] == LONG_TYPED)
        self.assertEqual((shaken["source"], shaken["time"]), ("terminal", "2026-10-28T02:07:00Z"))

    def test_history_only_prompts_and_drafts(self):
        sources = {r["text"]: r["source"] for r in self.rows}
        self.assertEqual(sources[GUIDED], "terminal-history")
        self.assertEqual(sources["/btw what are you working on?"], "terminal-history")
        self.assertNotIn(DRAFT, self.texts)  # a piece of SENT, typed 30 s before it

    def test_a_subagent_someone_typed_into_is_read(self):
        lane = next(r for r in self.rows if r["session"] == LANE)
        self.assertEqual(lane["source"], "terminal")
        self.assertEqual(lane["title"], "🛡️ GuardLane")

    def test_a_kickoff_is_not_the_rename_line_it_holds(self):
        self.assertNotIn(KICKOFF, self.texts)
        self.assertNotIn(KICK_RENAME, self.texts)  # the session typed it into its own pane

    def test_pause_row_stays_labelled_when_no_script_resumed_this_pane(self):
        pause = next(r for r in self.rows if r["text"] == "/pause")
        self.assertEqual((pause["source"], pause["session"], pause["time"]), (PAUSE, LEAD, "2026-10-28T02:50:00Z"))
        self.assertNotIn(RESUME_NOTE, self.texts)  # the Escape call typed into KICKED, not LEAD
        self.assertNotIn(NUDGE, self.texts)  # a call typed into LEAD, but it pressed no Escape

    def test_a_fork_does_not_repeat_its_parents_messages(self):
        self.assertEqual(self.texts.count(TYPED), 1)
        self.assertEqual(self.texts.count("I'm getting super excited."), 1)
        self.assertEqual(next(r["session"] for r in self.rows if r["text"] == TYPED), LEAD)
        self.assertEqual(next(r["session"] for r in self.rows if r["text"] == AFTER_FORK), FORK)

    def test_filters(self):
        self.assertEqual([r["session"] for r in rows(self.root, "--session", "01a17652")], [LANE])
        self.assertEqual([r["text"] for r in rows(self.root, "--grep", "raj ASKED")], [TYPED])
        cut = rows(self.root, "--grep", "Raj", "--max-chars", "10")[0]
        self.assertEqual(cut["text"], "Why are w…")
        self.assertTrue(cut["truncated"])

    def test_text_output(self):
        done = run(self.root, "--grep", "Raj")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout, f"2026-10-28T02:01:00Z  terminal  {LEAD}  🎼 ORCH: orchestration lead  "
                                      f"/home/sami/src/machcsl-riscv\n    {TYPED}\n")
        self.assertIn("left out 3 prompts never typed in a terminal", done.stderr)  # the launch prompt, the brief, the kickoff

    def test_bad_arguments(self):
        self.assertEqual(run(self.root, "--grep", "(").returncode, 2)
        done = subprocess.run([str(SCRIPT), "--since", "yesterday-ish"], capture_output=True, text=True)
        self.assertEqual(done.returncode, 2)


def tool_call(t: datetime, name: str, arguments: dict) -> dict:
    """An assistant entry with one tool call, as omp writes it."""
    return {"type": "message", "id": "a2", "parentId": "p", "timestamp": stamp(t),
            "message": {"role": "assistant", "content": [{"type": "toolCall", "id": "toolu_1", "name": name, "arguments": arguments}]}}


SENDER = "01a174f7-1434-74b1-acbe-7b0d6fcf412d"
RECEIVER = "01a16c67-0000-7000-8000-000000000001"
WIND = ("Sami, 22:36Z: there are too many agents on this box and the ones that are finished should be spun down. "
        "Your three pull requests are merged, so you are in that group.")
BRIEF = ("You run design r2-b of speed lane R2 (dispatch://INFRA-167, plan Task 4.2). Your design is fewer lia/nia "
         "certificate searches per goal, through a better problem reduction before the oracle. Read these first: "
         "{lanes}/r2/BRIEF.md, skill://choosing-speed-work, and the skills that BRIEF.md names. You make all decisions "
         "inside your own work. Do not ask for approval of them. Your workspace is /home/sami/src/speed-r2-b.")
SEND_BRIEF = """#!/usr/bin/env bash
# Send each lane design session its brief through tmux send-keys.
set -euo pipefail
pane=$1 lane=$2 design=$3
LANES={lanes}
case "$lane-$design" in
  r2-b) idea="fewer lia/nia certificate searches per goal, through a better problem reduction before the oracle" ;;
esac
msg="You run design $lane-$design of speed lane ${{lane^^}} (dispatch://INFRA-167, plan Task 4.2). Your design is $idea. \\
Read these first: $LANES/$lane/BRIEF.md, skill://choosing-speed-work, and the skills that BRIEF.md names. You make all \\
decisions inside your own work. Do not ask for approval of them. Your workspace is /home/sami/src/speed-$lane-$design."
tmux send-keys -t "$pane" -l "$msg"
tmux send-keys -t "$pane" Enter
"""
FILED = "Note from LaneStart: one autoresearch.sh run takes about 8 to 15 minutes, so give each call a timeout of 1800 seconds."
OWN = "Lower METRIC wall_s of autoresearch.sh with METRIC verdict_mismatch at 0, by removing most of the cost."
KEPT = "Okay, fucking let it rip. And keep the pilot on one region until it works."
RENAME = "/rename 🪓 R2B: speed lane r2-b"
PROMPT = ("Call the bash tool exactly once with async set to true (run in background) and timeout 0 for the command: "
          "sleep 90; echo JOB_FINISHED . Do not wait for it, do not poll it, do not call any other tool at all.")
DRIVER = f"""#!/usr/bin/env bash
S=$1
T() {{ timeout 20 tmux -L iwrlane -f /dev/null "$@"; }}
PROMPT="{PROMPT}"
T send-keys -t "$S" -l "$PROMPT"; sleep 1; T send-keys -t "$S" Enter
"""
RESUMED = "From TASKCOACH (task-making lead): you are resumed on Sami's word at 15:10Z. Wrap up only, then stop."
# The 2026-10-28 shape: a script, written by a write call and since deleted, presses Escape on a
# pane that shows the pause screen, then types the wrap-up prompt into it.
RESUME_PY = f'''import subprocess, time
for target in ("%23", "%24"):
    subprocess.run(["tmux", "send-keys", "-t", target, "Escape"])
    time.sleep(3)
    subprocess.run(["tmux", "send-keys", "-t", target, "-l", {RESUMED!r}])
    subprocess.run(["tmux", "send-keys", "-t", target, "Enter"])
'''
FORK2 = "01a17147-0000-7000-8000-000000000002"


class AgentsTypingIntoPanes(unittest.TestCase):
    """Rules 9 and 10 on the shapes found on 2026-10-23/24/25/28: an eval cell that types through a
    helper and never says "tmux", a script that fills in a template, a brief sent from a file, a
    script deleted after it ran (seen only in the write call that made it), an agent sending /rename
    into its own pane, and a script that presses Escape on a paused pane and types a wrap-up prompt."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        base = Path(cls.tmp.name)
        root = base / "agent"
        lanes = base / "lanes"
        script = base / "LaneStart" / "send-brief.sh"
        script.parent.mkdir(parents=True)
        script.write_text(SEND_BRIEF.format(lanes=lanes))
        script.chmod(0o755)
        note = base / "LaneStart" / "note.md"
        note.write_text(FILED + "\n")
        brief = BRIEF.format(lanes=lanes)
        # The sender's file was moved off the sessions disk and left as a symlink, as on 2026-10-27.
        moved = write_session(base / "moved" / f"2026-10-25T21-28-32-052Z_{SENDER}.jsonl", SENDER, "/home/sami/src",
                              "🔀 SWITCH", [
            tool_call(at(0), "eval", {"language": "py", "title": "Send wind-down instructions", "code":
                      f'WIND = {{\n "%144": {json.dumps(WIND)},\n}}\nfor p, msg in WIND.items():\n'
                      f'    tm("send-keys","-t",p,"-l",msg); time.sleep(0.5)\n    tm("send-keys","-t",p,"Enter")\n'}),
            tool_call(at(1), "bash", {"command": f"S={script}; $S %80 r2 b && echo sent"}),
            tool_call(at(2), "bash", {"command": f'tmux send-keys -t %81 -l "$(cat {note})"; tmux send-keys -t %81 Enter'}),
            tool_call(at(3), "bash", {"command": f"echo {json.dumps(KEPT)} >> /tmp/quotes.md"}),  # quotes, never types
            tool_call(at(6), "write", {"path": str(base / "gone" / "drive.sh"), "content": DRIVER}),  # deleted since
            tool_call(at(6.2), "bash", {"command": f"bash {base / 'gone' / 'drive.sh'} main"}),
            tool_call(at(7), "write", {"path": str(base / "gone" / "resume.py"), "content": RESUME_PY}),
            tool_call(at(7.1), "bash", {"command": f"python3 {base / 'gone' / 'resume.py'}"}),
        ])
        link = root / "sessions" / "-src" / moved.name
        link.parent.mkdir(parents=True)
        link.symlink_to(moved)
        receiver = [
            user(at(0.5), WIND),
            user(at(1.5), brief),
            user(at(2.5), FILED),
            user(at(3.5), KEPT),
            user(at(4.5), OWN),
            # The receiver forwards what it was sent to another pane: a call of its own, after the text.
            tool_call(at(4.8), "bash", {"command": f"tmux send-keys -t %80 -l {json.dumps(OWN)}"}),
            # It runs a slash command by typing into its own pane: a call of its own, before the text,
            # though the history row's whole second is earlier than the call's millisecond time.
            tool_call(at(5) + timedelta(milliseconds=500), "bash",
                      {"command": f"tmux send-keys -t \"$TMUX_PANE\" -l '{RENAME}' && tmux send-keys -t \"$TMUX_PANE\" Enter"}),
            user(at(6.5), PROMPT),
            user(at(7.3), RESUMED),
        ]
        receiver_dir = root / "sessions" / "-src-speed-r2-b"
        write_session(receiver_dir / f"2026-10-24T05-34-00-000Z_{RECEIVER}.jsonl", RECEIVER, "/home/sami/src/speed-r2-b",
                      "🪓 R2B", receiver)
        # A fork of the receiver holds copies of its entries, the forwarding call included. A fork also
        # gets copies of the files below its parent's directory, so one session id can have two files.
        fork = receiver_dir / f"2026-10-28T02-10-00-000Z_{FORK2}.jsonl"
        write_session(fork, FORK2, "/home/sami/src/speed-r2-b", "🪓 R2B", receiver, timestamp=stamp(at(10)), parentSession=RECEIVER)
        write_session(fork.with_suffix("") / f"2026-10-24T05-34-00-000Z_{RECEIVER}.jsonl", RECEIVER, "/home/sami/src/speed-r2-b",
                      "🪓 R2B", receiver)
        write_history(root, [(WIND, at(0.5), RECEIVER), (brief, at(1.5), RECEIVER), (FILED, at(2.5), RECEIVER),
                             (KEPT, at(3.5), RECEIVER), (OWN, at(4.5), RECEIVER), (RENAME, at(5), RECEIVER),
                             (PROMPT, at(6.5), RECEIVER), ("/pause", at(7.25), RECEIVER), (RESUMED, at(7.3), RECEIVER)])
        cls.done = run(root, "--json")
        cls.texts = [json.loads(r)["text"] for r in cls.done.stdout.splitlines()]

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_eval_cell_typing_through_a_helper(self):
        self.assertNotIn(WIND, self.texts)

    def test_template_script_and_brief_file(self):
        self.assertFalse([t for t in self.texts if t.startswith("You run design")])
        self.assertNotIn(FILED, self.texts)

    def test_deleted_script_seen_in_its_write_call(self):
        self.assertNotIn(PROMPT, self.texts)

    def test_slash_command_typed_into_its_own_pane(self):
        self.assertNotIn(RENAME, self.texts)

    def test_pause_toggle_a_script_pressed_is_left_out(self):
        self.assertNotIn(RESUMED, self.texts)
        self.assertNotIn("/pause", self.texts)  # the call that pressed Escape also typed into this session
        self.assertIn("and 1 pause toggles agents pressed", self.done.stderr)

    def test_typed_text_stays(self):
        self.assertEqual(self.done.returncode, 0, self.done.stderr)
        self.assertEqual(self.texts, [KEPT, OWN])  # OWN once: the fork's copies are not read, nor its copied call
        self.assertIn("6 texts agents typed", self.done.stderr)


class LargeFile(unittest.TestCase):
    def test_binary_search_skips_old_entries_and_keeps_new_ones(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "agent"
            filler = [assistant(at(-600 + i * 0.1), "x" * 2000) for i in range(1500)]  # about 3 MB, all hours early
            write_session(root / "sessions" / "-src" / f"2026-10-21T00-00-00-000Z_{LEAD}.jsonl", LEAD, "/src", "big",
                          filler + [user(at(1), TYPED), assistant(at(200), "after the window"), user(at(201), "late")])
            write_history(root, [(TYPED, at(1), LEAD), ("late", at(201), LEAD)])
            self.assertEqual([r["text"] for r in rows(root)], [TYPED])


class LinesThatAreNotObjects(unittest.TestCase):
    def test_a_json_list_line_is_skipped_not_fatal(self):
        # A file under sessions/ that is not omp's (here, one whose lines are JSON lists), and a list
        # line inside a session, crashed the run with AttributeError on 2026-12-20.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "agent"
            stray = root / "sessions" / "-src" / f"2026-10-21T00-00-00-000Z_{OLD}.jsonl"
            stray.parent.mkdir(parents=True)
            stray.write_text('["not", "a", "session"]\n[{"role":"user"}]\n')
            write_session(root / "sessions" / "-src" / f"2026-10-21T00-00-01-000Z_{LEAD}.jsonl", LEAD, "/src", "list",
                          [user(at(1), TYPED)])
            session = next((root / "sessions" / "-src").glob(f"*_{LEAD}.jsonl"))
            with session.open("a") as fh:
                fh.write(json.dumps([{"type": "message", "role": "user", "timestamp": stamp(at(2))}],
                                    separators=(",", ":")) + "\n")
            write_history(root, [(TYPED, at(1), LEAD)])
            self.assertEqual([r["text"] for r in rows(root)], [TYPED])


class KeptBetweenRuns(unittest.TestCase):
    def test_a_kept_listing_still_finds_a_subagent_added_after_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "agent"
            Store(root)
            lead_dir = root / "sessions" / "-src-machcsl-riscv" / f"2026-10-21T17-57-29-198Z_{LEAD}"
            moved = Path(tmp) / "durable" / "GuardLane.jsonl"  # a transcript moved off the disk, behind a symlink
            moved.parent.mkdir()
            (lead_dir / "GuardLane.jsonl").rename(moved)
            (lead_dir / "GuardLane.jsonl").symlink_to(moved)
            old = at(-120).timestamp()
            for d in [root / "sessions", *(p for p in (root / "sessions").rglob("*") if p.is_dir())]:
                os.utime(d, (old, old))  # old enough for the first run to keep every listing
            self.assertIn(LANE, {r["session"] for r in rows(root)})
            kept = json.loads(next(Path(tmp).glob("sami-said-*/walk-*.json")).read_text())["dirs"]
            self.assertIn(["GuardLane.jsonl", "j", str(moved)], kept[str(lead_dir)][3])
            self.assertIn(LANE, {r["session"] for r in rows(root)})  # read through the kept target
            new_lane = "01a17652-0000-7000-8000-00000000000a"
            (lead_dir / "NewLane.jsonl").write_text(
                line({"type": "session", "version": 3, "id": new_lane, "timestamp": stamp(at(-60)), "cwd": "/src", "title": "NewLane"})
                + line(user(at(32), "and what does the new lane do?")))
            con = sqlite3.connect(root / "history.db")
            con.execute("INSERT INTO history (prompt, created_at, cwd, session_id) VALUES (?, ?, ?, ?)",
                        ("and what does the new lane do?", int(at(32).timestamp()), "/src", new_lane))
            con.commit()
            con.close()
            new = next(r for r in rows(root) if r["session"] == new_lane)
            self.assertEqual((new["source"], new["title"]), ("terminal", "NewLane"))

    def test_a_typing_call_appended_after_a_run_is_read_from_where_it_stopped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "agent"
            Store(root)
            coach = root / "sessions" / "-src-example-task-repo" / f"2026-10-23T21-15-45-293Z_{COACH}.jsonl"
            lines = coach.read_text().splitlines(keepends=True)
            coach.write_text("".join(lines[:-1]))  # without the call that typed NUDGE into LEAD's pane
            self.assertIn(NUDGE, [r["text"] for r in rows(root)])
            kept = json.loads(next(Path(tmp).glob("sami-said-*/rule9-*.json")).read_text())["files"][str(coach)]
            self.assertEqual(kept["to"], coach.stat().st_size)
            with coach.open("a") as fh:
                fh.write(lines[-1])
            self.assertNotIn(NUDGE, [r["text"] for r in rows(root)])


WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
# Dispatch's issues page and newest-event shapes for sami-said's calls (dispatch_v2/sami-said.json).
SAMI_SAID = json.loads((dispatch_v2_routes.DATA / "sami-said.json").read_text())
# Production's 400 answer to an undeclared query key (dispatch_v2/query-key-unknown.json): it names `updated_since`.
REFUSAL = json.loads((dispatch_v2_routes.DATA / "query-key-unknown.json").read_text())
# Each route the fake serves: its handler, and the query keys it serves. A key the route declares and the fake does
# not serve is refused, so the fake never answers a filter it ignored.
SERVED = {
    "/api/v2/issues": ("serve_issues", {"updated_from", "limit", "offset"}),
    "/api/v2/issues/{key}/events": ("serve_events", {"sort", "limit", "offset"}),
    "/api/v2/messages/{id}": ("serve_message", {"session"}),
}
NEWEST = "DEMO-1157"  # the most recently updated issue: its newest event is the head of the log
DECOY = "DEMO-2000"  # the most recently updated issue on the first page of the issues list
OWNER = "owner@example.invalid"
OTHER_AUTHOR = "other@example.invalid"


def when(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as e:
        raise Refused(400, {"code": "QUERY_INVALID", "error": f"fake: {value!r} is not a time"}) from e


def issue_rows(now: datetime) -> list[dict]:
    """The issues list as v2 sorts it, by status and rank and not by time: three pages at the route's largest limit,
    NEWEST on the last of them and DECOY the newest of the first. Every row was updated in the last ten minutes, so the
    first lookback of sami-said finds them all. Each row is the captured row of dispatch_v2/sami-said.json with its own
    key and time."""
    largest = BOUNDS["/api/v2/issues"][1]
    captured = SAMI_SAID["issues"]["items"][0]
    rows = [{**captured, "key": f"DEMO-{2000 + n}", "updated_at": stamp(now - timedelta(minutes=2, milliseconds=n))}
            for n in range(2 * largest + 20)]
    rows.insert(2 * largest + 10, {**captured, "key": NEWEST, "updated_at": stamp(now - timedelta(minutes=1))})
    return rows


def message_item(mid: str, t: datetime, author: str, body: str) -> dict:
    """GET /api/v2/messages/<id> as production answers it: the message's fields at the top level
    (scripts/tests/dispatch_v2/message.json)."""
    return {"id": mid, "issue_key": None, "author": {"kind": "user", "id": author}, "body": body,
            "created_at": stamp(t), "replies": []}


class FakeDispatch(http.server.BaseHTTPRequestHandler):
    events: list[dict] = []
    issues: list[dict] = []  # GET /api/v2/issues, in the list's order
    messages: dict[str, tuple[str, dict]] = {}  # GET /api/v2/messages/<id>: the session it was sent to, and the item
    calls: list[Call] = []  # every request of the /api routes
    seen: list[str] = []
    subscribes: list[dict] = []  # every frame a live socket read first, a subscribe
    pongs: list[bytes] = []  # every pong's payload
    faults: list[str] = []  # what the client sent against RFC 6455 or the live socket's frames
    # How the live socket's event feed behaves, as Dispatch's can: None; "pause" (no event for
    # PAUSE_S after each event of BREAK_AFTER while more remain, only pings and heartbeat frames, as
    # a slow catch-up page is); "ended" (an ended frame (behind) there, as when the feed falls
    # behind); "close" (close 4001 there, as at the socket's age); "dead" (close 1012 right after
    # every events_start, as a restart loop does); "missing" (GET /ws/live answers 404, as a
    # Dispatch before the live socket does); "refuse" (an error frame answers the subscribe);
    # "no-head" (no issue was updated recently, so the read has no head to aim at).
    mode: str | None = None
    # Where a feed breaks: inside the window's own rows, whatever id the read resumes from. Every
    # fourth event broke it while the read began at 199; since 9f625a82 it begins at the head less
    # sami-said's replay tail (110 here), and 24 breaks of PAUSE_S each outran the run's limit.
    BREAK_AFTER = frozenset({303, 307})
    PAUSE_S = 4.0
    # The issues list as a list that changes while it is read. CUT: the instant the first page of each read names in
    # its Dispatch-As-Of header, where the fake then takes `as_of` as a route that names a cut declares it (None: it
    # names none and takes no `as_of`, as production at 36267ca7); a test that sets it runs check against
    # dispatch_v2_routes.cut_routes, which declares `as_of` there. MOVES: the reads (the first is 1) during which, once
    # their first page is served, its last row and the first row of the next page swap places. DROPS: the reads during
    # which, then, the row at DROPPED_AT leaves the list. A later page sent with `as_of` leaves out of its rows what
    # ABSENT, a Dispatch-As-Of-Absent header in production's form (dispatch_v2_routes.captured_absent), names, and sends
    # that header, or, with REFUSE, is HTTP 400 with that body (production's error envelope). READS: the reads so far,
    # counted by their pages at offset 0.
    cut: str | None = None
    moves: Container[int] = ()
    drops: Container[int] = ()
    absent: str | None = None
    refuse: dict | None = None
    reads = 0
    DROPPED_AT = 1  # on the first page

    def log_message(self, *args):
        pass

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        self.seen.append(self.headers.get("Authorization", ""))
        if url.path == "/ws/live":
            if self.mode == "missing":
                self.send_error(404)
            else:
                self.upgrade()
            return
        query = dict(urllib.parse.parse_qsl(url.query, keep_blank_values=True))
        route, self.named = None, {}
        try:
            route = self.route_of()
            name, served = SERVED.get(route, (None, set()))
            if name is None:
                raise Refused(404, {"code": "NOT_FOUND", "error": f"fake: it serves no GET {route}"})
            if extra := sorted(set(query) - served - ({"as_of"} if self.cut else set())):
                raise Refused(400, {"code": "QUERY_KEY_UNKNOWN", "error": f"fake: it does not serve the query key "
                                                                          f"{', '.join(extra)} of GET {route}"})
            status, body = 200, getattr(self, name)(params_of(route, url.path), query)
        except Refused as r:
            status, body = r.status, r.body
        self.calls.append(Call("GET", url.path, query, route, status))
        self.reply(body, status, self.named)

    def route_of(self) -> str:
        """The route template of routes.json that serves this call (dispatch_v2_routes.check). Where check refuses the
        call, production's answer: 400 QUERY_KEY_UNKNOWN for a query key its route does not declare, else 404."""
        url = urllib.parse.urlsplit(self.path)
        try:
            return dispatch_v2_routes.check("GET", url.geturl())["path"]
        except dispatch_v2_routes.QueryKeyUnknown as e:
            raise Refused(400, key_unknown(e.route, e.keys[0])) from e
        except AssertionError as e:
            raise Refused(404, {"code": "NOT_FOUND", "error": str(e)}) from e

    def serve_issues(self, params: dict, query: dict) -> dict:
        start = when(query["updated_from"]) if "updated_from" in query else None
        found = [] if self.mode == "no-head" else [i for i in self.issues
                                                   if start is None or when(i["updated_at"]) >= start]
        answer = page("/api/v2/issues", found, query)
        at_cut = answer["offset"] > 0 and "as_of" in query
        if at_cut and self.refuse:
            raise Refused(400, self.refuse)
        if at_cut and self.absent:
            answer["items"] = left_out(answer["items"], self.absent)
            self.named["Dispatch-As-Of-Absent"] = self.absent
        if answer["offset"] == 0:
            FakeDispatch.reads += 1
            if self.cut:
                self.named["Dispatch-As-Of"] = self.cut
            # Every row is in the window, so FOUND is in the list's order.
            if FakeDispatch.reads in self.moves:
                n = answer["limit"]
                self.issues[n - 1], self.issues[n] = self.issues[n], self.issues[n - 1]
            if FakeDispatch.reads in self.drops:
                del self.issues[self.DROPPED_AT]
        return answer

    def serve_events(self, params: dict, query: dict) -> dict:
        order = query.get("sort", "seq")
        if order not in ("seq", "-seq"):
            raise Refused(400, {"code": "QUERY_INVALID",
                                "error": f"fake: it sorts events by seq or -seq, not {order!r}"})
        found = sorted((e for e in self.events if e["issue_key"] == params["key"]), key=lambda e: e["seq"],
                       reverse=order == "-seq")
        return page("/api/v2/issues/{key}/events", found, query)

    def serve_message(self, params: dict, query: dict) -> dict:
        session, item = self.messages.get(params["id"], (None, None))
        if item is None or query.get("session") != session:
            raise Refused(404, {"code": "NOT_FOUND",
                                "error": f"fake: no message {params['id']} sent to session {query.get('session')}"})
        return item

    def upgrade(self):
        key = self.headers.get("Sec-WebSocket-Key", "")
        if self.headers.get("Upgrade", "").lower() != "websocket" or self.headers.get("Sec-WebSocket-Version") != "13" or not key:
            self.faults.append(f"not a WebSocket upgrade: {dict(self.headers)}")
            self.send_error(400)
            return
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", base64.b64encode(hashlib.sha1(key.encode() + WS_GUID).digest()).decode())
        self.end_headers()
        self.close_connection = True
        try:
            self.feed()
        except (BrokenPipeError, ConnectionResetError, EOFError):
            pass  # the client gave up on a silent subscription and subscribed again

    def ws_read(self) -> tuple[int, bytes]:
        """One frame from the client: its opcode and its payload, unmasked."""
        head = self.rfile.read(2)
        if len(head) < 2:
            raise EOFError
        n = head[1] & 0x7F
        if n == 126:
            (n,) = struct.unpack("!H", self.rfile.read(2))
        elif n == 127:
            (n,) = struct.unpack("!Q", self.rfile.read(8))
        if not head[1] & 0x80:
            self.faults.append("an unmasked client frame")
            return head[0] & 0x0F, self.rfile.read(n)
        key = self.rfile.read(4)
        return head[0] & 0x0F, bytes(b ^ key[i % 4] for i, b in enumerate(self.rfile.read(n)))

    def ws_send(self, opcode: int, payload: bytes, fin: bool = True):
        n = len(payload)
        size = bytes([n]) if n < 126 else bytes([126]) + struct.pack("!H", n) if n < 1 << 16 else bytes([127]) + struct.pack("!Q", n)
        self.wfile.write(bytes([(0x80 if fin else 0) | opcode]) + size + payload)

    def send_frame(self, frame: dict):
        self.ws_send(0x1, json.dumps(frame).encode())

    def drain(self):
        """Hold the socket open, as Dispatch's feed stays live, until the client closes it."""
        while True:
            op, data = self.ws_read()
            if op == 0xA:
                self.pongs.append(data)
            elif op == 0x8:
                self.ws_send(0x8, data[:2])
                return
            else:
                self.faults.append(f"a frame of opcode {op} after the subscribe: {data[:80]!r}")

    def ws_close(self, code: int, reason: str = ""):
        self.ws_send(0x8, struct.pack("!H", code) + reason.encode())
        self.drain()

    def feed(self):
        op, data = self.ws_read()
        sub = json.loads(data)
        self.subscribes.append(sub)
        if op != 0x1 or set(sub) != {"type", "sub", "view", "resume"} or sub["type"] != "subscribe" \
                or sub["view"] != {"kind": "events"} or not str(sub["resume"].get("since", "")).isdecimal():
            self.faults.append(f"not an events subscribe frame: {sub}")
        if self.mode == "refuse":
            self.send_frame({"type": "error", "sub": sub["sub"], "code": "INVALID_FRAME", "message": "resume.since must be a decimal event id"})
            return self.drain()
        since, head = int(sub["resume"]["since"]), max(e["id"] for e in self.events)
        start = since if since <= head else head  # a resume above the head starts at the head
        self.ws_send(0x9, b"are you there")
        self.send_frame({"type": "heartbeat"})
        self.send_frame({"type": "snapshot", "sub": "pipeline", "body": {}})  # another subscription's frame
        self.send_frame({"type": "events_start", "sub": sub["sub"], "since": str(start), "replay_complete": since <= head})
        if self.mode == "dead":
            return self.ws_close(1012)
        backlog = [e for e in self.events if e["id"] > start]
        for n, e in enumerate(backlog, 1):
            frame = json.dumps({"type": "event", "sub": sub["sub"], "id": str(e["id"]), "event": e}).encode()
            if n == 2:  # one message in three frames, with a ping between two of them
                self.ws_send(0x1, frame[:10], fin=False)
                self.ws_send(0x9, b"mid-message")
                self.ws_send(0x0, frame[10:20], fin=False)
                self.ws_send(0x0, frame[20:])
            else:
                self.ws_send(0x1, frame)
            if e["id"] in self.BREAK_AFTER and n < len(backlog):
                if self.mode == "ended":
                    self.send_frame({"type": "ended", "sub": sub["sub"], "reason": "behind"})
                    return self.drain()
                if self.mode == "close":
                    return self.ws_close(4001, "max age")
                if self.mode == "pause":
                    for _ in range(int(self.PAUSE_S / 0.5)):
                        time.sleep(0.5)
                        self.ws_send(0x9, b"")
                        self.send_frame({"type": "heartbeat"})
        self.drain()

    def reply(self, body, status: int = 200, headers: dict | None = None):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)


def event(eid: int, t: datetime, kind: str, payload: dict, actor: str = OWNER, issue: str | None = NEWEST) -> dict:
    return {"id": eid, "issue_key": issue, "artifact_id": None, "project": "DEMO", "seq": eid, "type": kind,
            "actor": {"kind": "user", "id": actor}, "notify": True, "created_at": stamp(t), "payload": payload}


def start_dispatch(base: Path) -> tuple[http.server.ThreadingHTTPServer, dict]:
    """The fake Dispatch with its events, serving; and the environment that points sami-said at it."""
    older = [event(i, at(-300 + i), "artifact.version", {"name": "spec.md"}) for i in range(1, 200)]
    FakeDispatch.mode, FakeDispatch.cut, FakeDispatch.reads = None, None, 0
    FakeDispatch.moves, FakeDispatch.drops, FakeDispatch.absent, FakeDispatch.refuse = (), (), None, None
    FakeDispatch.seen, FakeDispatch.subscribes, FakeDispatch.pongs, FakeDispatch.faults = [], [], [], []
    FakeDispatch.issues, FakeDispatch.messages, FakeDispatch.calls = issue_rows(datetime.now(UTC)), {}, []
    FakeDispatch.events = older + [
        event(300, at(-65), "comment.created", {"id": "c-early", "body": "before the window"}),
        event(301, at(5), "message.created", {"id": "407cb29c-fcc3-406e-8fd8-ecc6d9076ba4", "body": "I'm getting super excited.",
                                              "author": {"id": OWNER, "kind": "user"}, "target": f"session:{LEAD}"},
              issue=None),
        event(302, at(6), "message.created", {"id": "99999999-0000-4000-8000-000000000000", "body": "Someone else's Dispatch message.",
                                              "author": {"id": OTHER_AUTHOR, "kind": "user"}, "target": f"session:{LEAD}"},
              actor=OTHER_AUTHOR, issue=None),
        event(303, at(38), "comment.created", {"id": "8dbb79ac-7e38-47e5-8913-e5f673adaa8b", "body": "Why are we relitigating it?",
                                               "ask_question": "Does Lean start on each edge when its two ends agree?"}),
        event(304, at(39), "ask.answered", {"id": "d3a51496-e7ed-4044-864a-0205e8d61e88", "question": "Where does state live?",
                                            "answer": {"selected": ["English in git, state in Postgres"], "text": None},
                                            "author": {"kind": "session", "id": LEAD, "origin": {"session_title": "ORCH"}}}),
        event(305, at(40), "user_state.updated", {"login": OWNER, "pins": ["x" * 70_000]}),  # a frame over 64 KiB
        event(306, at(41), "comment.created", {"id": "c-other", "body": "not the owner's"}, actor=OTHER_AUTHOR),
        event(307, at(42), "message.created", {"id": "m-lane", "body": "/rename gateway", "target": f"session:{LANE}",
                                               "author": {"id": OWNER, "kind": "user"}}, issue=None),
        event(308, at(42.1), "message.delivery", {"message_id": "m-lane", "title": "⛩️ GATE: gateway"}, actor="system", issue=None),
        event(309, at(50), "artifact.approved", {"name": "spec.md", "reason": "Ship it", "version": 9}),
        event(310, at(130), "comment.created", {"id": "c-late", "body": "after the window"}),
    ]
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeDispatch)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    config = base / "envoy.json"
    config.write_text(json.dumps({"dispatch": {"enabled": True, "serverUrl": f"http://127.0.0.1:{server.server_port}",
                                               "token": "test-token"}}))
    return server, {"ENVOY_CONFIG_FILE": str(config), "DISPATCH_URL": "", "DISPATCH_TOKEN": "", "DISPATCH_TOKEN_FILE": ""}


DISPATCH_ROWS = [
    ("DISPATCH comment", "Why are we relitigating it?"),
    ("DISPATCH answer", "[English in git, state in Postgres]"),
    ("DISPATCH message", "/rename gateway"),
    ("DISPATCH approval", "Ship it"),
]
INVENTORY = [r for r in dispatch_v2_routes.calls() if r["program"] == "sami-said"]
RECORDED: dict[str, list[Call]] = {}  # the calls of each scenario of DispatchFeedFaults, for its inventory test


class DispatchOption(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        base = Path(cls.tmp.name)
        cls.root = base / "agent"
        Store(cls.root)
        cls.server, env = start_dispatch(base)
        cls.rows = rows(cls.root, "--dispatch", "--dispatch-user", OWNER, env=env)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.tmp.cleanup()

    def test_dispatch_rows_are_labelled_and_windowed(self):
        found = [(r["source"], r["text"]) for r in self.rows if r["source"].startswith("DISPATCH")]
        self.assertEqual(found, DISPATCH_ROWS)

    def test_dispatch_rows_carry_refs_and_context(self):
        comment = next(r for r in self.rows if r["source"] == "DISPATCH comment")
        self.assertEqual(comment["ref"], "dispatch://DEMO-1157/comment/8dbb79ac-7e38-47e5-8913-e5f673adaa8b")
        self.assertEqual(comment["context"], "reply to ask: Does Lean start on each edge when its two ends agree?")
        answer = next(r for r in self.rows if r["source"] == "DISPATCH answer")
        self.assertEqual(answer["ref"], "dispatch://DEMO-1157/ask/d3a51496-e7ed-4044-864a-0205e8d61e88")
        self.assertEqual(answer["session"], LEAD)
        self.assertEqual(answer["title"], "🎼 ORCH: orchestration lead")  # the local session's title wins
        message = next(r for r in self.rows if r["source"] == "DISPATCH message")
        self.assertEqual((message["session"], message["title"]), (LANE, "🛡️ GuardLane"))

    def test_dispatch_turns_are_checked_and_not_repeated(self):
        turns = [r for r in self.rows if r["source"] == "dispatch-turn"]
        self.assertEqual([(r["text"], r["author"]) for r in turns], [("I'm getting super excited.", OWNER)])
        self.assertEqual(sum(r["text"] == "I'm getting super excited." for r in self.rows), 1)

    def test_bearer_comes_from_envoy_json(self):
        self.assertTrue(FakeDispatch.seen)
        self.assertEqual(set(FakeDispatch.seen), {"Bearer test-token"})

    def test_the_live_socket_is_spoken_as_rfc_6455_asks(self):
        self.assertTrue(FakeDispatch.subscribes)
        self.assertEqual(FakeDispatch.faults, [])  # masked frames, and one events subscribe per socket
        self.assertEqual({s["sub"] for s in FakeDispatch.subscribes}, {"sami-said"})
        self.assertIn(b"are you there", FakeDispatch.pongs)  # a ping before the feed starts
        self.assertIn(b"mid-message", FakeDispatch.pongs)  # a ping between two frames of one message


class DispatchRun(unittest.TestCase):
    """--dispatch runs over one Store against one fake Dispatch, each with the events, the messages and the live
    socket's mode that the fake serves for that run."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        base = Path(cls.tmp.name)
        cls.root = base / "agent"
        Store(cls.root)
        cls.server, cls.env = start_dispatch(base)

    @classmethod
    def tearDownClass(cls):
        FakeDispatch.mode = None
        cls.server.shutdown()
        cls.tmp.cleanup()

    def run_with(self, mode: str | None, events: list[dict] | None = None,
                 messages: dict[str, tuple[str, dict]] | None = None,
                 issues: list[dict] | None = None) -> tuple[subprocess.CompletedProcess, list[dict]]:
        kept, kept_issues = FakeDispatch.events, FakeDispatch.issues
        FakeDispatch.mode, FakeDispatch.subscribes, FakeDispatch.calls = mode, [], []
        FakeDispatch.events, FakeDispatch.issues = events or kept, issues or kept_issues
        FakeDispatch.messages = messages or {}
        try:
            done = run(self.root, "--json", "--dispatch", "--dispatch-user", OWNER, env=self.env)
        finally:
            FakeDispatch.events, FakeDispatch.issues, FakeDispatch.messages = kept, kept_issues, {}
        return done, [json.loads(line) for line in done.stdout.splitlines()]

    def dispatch_rows(self, found: list[dict]) -> list[tuple[str, str]]:
        return [(r["source"], r["text"]) for r in found if r["source"].startswith("DISPATCH")]

    def resumes(self) -> list[str]:
        """The `since` of every subscribe, in order: the read's first, then each resume."""
        return [s["resume"]["since"] for s in FakeDispatch.subscribes]


class DispatchFeedFaults(DispatchRun):
    """The event feed as it can fail, first seen on the SSE log it replaced on 2026-10-28 15:55Z,
    when a --dispatch run printed no Dispatch rows and exited 0: a subscription that goes without
    an event or ends partway is resumed from its last event, and one that never delivers fails the
    run loudly, as does a Dispatch that refuses the socket or the subscription."""

    def test_a_subscription_silent_partway_is_resumed(self):
        done, found = self.run_with("pause")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.dispatch_rows(found), DISPATCH_ROWS)
        # Each pause, though it sends pings and heartbeat frames, outlasts the wait for an event.
        self.assertEqual(self.resumes()[-2:], ["303", "307"])

    def test_a_subscription_dispatch_ends_partway_is_resumed(self):
        done, found = self.run_with("ended")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.dispatch_rows(found), DISPATCH_ROWS)
        self.assertEqual(self.resumes()[-2:], ["303", "307"])

    def test_a_socket_the_server_closes_partway_is_resumed(self):
        done, found = self.run_with("close")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.dispatch_rows(found), DISPATCH_ROWS)
        self.assertEqual(self.resumes()[-2:], ["303", "307"])

    def test_reaching_the_head_ends_the_read(self):
        # The head, 310, inside the window: nothing after it stops the read, and the live feed stays
        # open and silent, so only reaching it ends the read (a silence would be retried, then fail).
        last = event(310, at(55), "comment.created", {"id": "c-head", "body": "the head"}, actor=OTHER_AUTHOR)
        done, found = self.run_with(None, FakeDispatch.events[:-1] + [last])
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.dispatch_rows(found), DISPATCH_ROWS)
        # One subscription read it all, from the head less sami-said's replay tail
        # (LIVE_REPLAY_SAFE, 200): 310 - 200.
        self.assertEqual(self.resumes(), ["110"])

    def test_with_no_head_silence_ends_the_read(self):
        # No issue updated recently: no head to search below, so the read starts at the log's start,
        # and with no event past the window to stop it, LIVE_IDLE_S of silence ends it.
        done, found = self.run_with("no-head", FakeDispatch.events[:-1])
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.dispatch_rows(found), DISPATCH_ROWS)
        self.assertEqual(self.resumes(), ["0"])

    def test_a_long_log_whose_tail_starts_inside_the_window_fails_loudly(self):
        # Longer than the tail, so the read resumes inside the log, and every event it gets is in
        # the window: what came before the tail is not read, and the run must say so.
        events = [event(i, at(10 + i * 0.01), "comment.created", {"id": f"c-{i}", "body": f"event {i}"})
                  for i in range(1, 312)]
        done, found = self.run_with(None, events)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertEqual(self.dispatch_rows(found), [])
        self.assertIn("the Dispatch live socket's replay reached back only to", done.stderr)

    def test_the_log_first_event_is_read_when_it_is_in_the_window(self):
        events = [event(1, at(10), "comment.created", {"id": "c-first", "body": "the log's first event"}),
                  event(2, at(20), "comment.created", {"id": "c-second", "body": "not the owner's"}, actor=OTHER_AUTHOR),
                  event(3, at(130), "comment.created", {"id": "c-late", "body": "after the window"})]
        done, found = self.run_with(None, events)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.dispatch_rows(found), [("DISPATCH comment", "the log's first event")])

    def test_a_feed_that_never_delivers_fails_loudly(self):
        done, found = self.run_with("dead")
        self.assertEqual(done.returncode, 1)
        self.assertEqual(self.dispatch_rows(found), [])
        self.assertIn(TYPED, [r["text"] for r in found])  # the transcript rows still print
        self.assertIn("--dispatch FAILED, so no Dispatch rows are listed", done.stderr)
        self.assertIn("never reached the newest event known at the start, 310", done.stderr)
        self.assertIn("(closed 1012) on 3 subscriptions in a row", done.stderr)
        self.assertTrue(done.stderr.rstrip().endswith("exit status 1"), done.stderr)

    def test_a_dispatch_without_the_live_socket_fails_loudly(self):
        done, found = self.run_with("missing")
        self.assertEqual(done.returncode, 1)
        self.assertEqual(self.dispatch_rows(found), [])
        self.assertIn("Dispatch's live socket (GET /ws/live) answered HTTP 404", done.stderr)
        self.assertTrue(done.stderr.rstrip().endswith("exit status 1"), done.stderr)

    def test_a_refused_subscription_fails_loudly(self):
        done, found = self.run_with("refuse")
        self.assertEqual(done.returncode, 1)
        self.assertEqual(self.dispatch_rows(found), [])
        self.assertIn("Dispatch refused the events subscription on its live socket: INVALID_FRAME", done.stderr)
        self.assertTrue(done.stderr.rstrip().endswith("exit status 1"), done.stderr)


SAMI_MESSAGE = "407cb29c-fcc3-406e-8fd8-ecc6d9076ba4"  # the Store's dispatch-turn that Sami wrote
OTHER_MESSAGE = "99999999-0000-4000-8000-000000000000"  # the Store's dispatch-turn that someone else wrote
DECOY_EVENT = 150  # an event of DECOY, older than the head


class DispatchCalls(DispatchRun):
    """The REST calls of --dispatch (call inventory rows SS1 to SS3): the issues list, read whole for its most recently
    updated issue; that issue's newest event, where the feed's read aims; and the author of a message whose
    message.created event the read did not reach."""

    def decoy_events(self) -> list[dict]:
        """The fake's events, with DECOY_EVENT an event of DECOY."""
        return [dict(e, issue_key=DECOY) if e["id"] == DECOY_EVENT else e for e in FakeDispatch.events]

    def read_anchor(self) -> tuple[subprocess.CompletedProcess, list[dict]]:
        """A read whose issues list has NEWEST on its last page and, on its first, DECOY with an older event."""
        done, found = self.run_with(None, self.decoy_events())
        RECORDED["the anchor"] = FakeDispatch.calls
        return done, found

    def read_message_authors(self) -> tuple[subprocess.CompletedProcess, list[dict]]:
        """A read whose feed holds neither message.created event of the Store's two dispatch-turns, so sami-said asks
        Dispatch who wrote each message."""
        events = [e for e in FakeDispatch.events if e["id"] not in (301, 302)]
        messages = {SAMI_MESSAGE: (LEAD, message_item(SAMI_MESSAGE, at(5), OWNER, "I'm getting super excited.")),
                    OTHER_MESSAGE: (LEAD, message_item(OTHER_MESSAGE, at(6), OTHER_AUTHOR,
                                                       "Someone else's Dispatch message."))}
        done, found = self.run_with(None, events, messages)
        RECORDED["the message author"] = FakeDispatch.calls
        return done, found

    def test_the_anchor_is_the_newest_issue_over_every_page(self):
        # v2 sorts the issues list by status and rank, not by time. A read of the first page alone takes DECOY for
        # the most recently updated issue and aims at DECOY_EVENT, so its first subscribe resumes from 0.
        done, found = self.read_anchor()
        self.assertEqual(done.returncode, 0, done.stderr)
        limit = BOUNDS["/api/v2/issues"][1]
        keys = [i["key"] for i in FakeDispatch.issues]
        # Three pages at that limit, NEWEST on the last of them and DECOY on the first.
        self.assertEqual(((len(keys) - 1) // limit, keys.index(NEWEST) // limit, keys.index(DECOY) // limit), (2, 2, 0))
        pages = [c for c in RECORDED["the anchor"] if c.route == "/api/v2/issues"]
        # Every page, at the route's largest limit (plan decision 2), in the first lookback.
        self.assertEqual([(c.query.get("limit"), c.query.get("offset"), c.status) for c in pages],
                         [(str(limit), str(n * limit), 200) for n in range(3)])
        events = [(c.path, c.query, c.status) for c in RECORDED["the anchor"]
                  if c.route == "/api/v2/issues/{key}/events"]
        self.assertEqual(events, [(f"/api/v2/issues/{NEWEST}/events", {"sort": "-seq", "limit": "1"}, 200)])
        self.assertEqual(self.resumes(), [str(310 - 200)])  # NEWEST's newest event less sami-said's replay tail
        self.assertEqual(self.dispatch_rows(found), DISPATCH_ROWS)

    def test_message_author_reads_the_top_level_author(self):
        done, found = self.read_message_authors()
        self.assertEqual(done.returncode, 0, done.stderr)
        asked = sorted((c.path, c.query, c.status) for c in RECORDED["the message author"]
                       if c.route == "/api/v2/messages/{id}")
        self.assertEqual(asked, [(f"/api/v2/messages/{SAMI_MESSAGE}", {"session": LEAD}, 200),
                                 (f"/api/v2/messages/{OTHER_MESSAGE}", {"session": LEAD}, 200)])
        self.assertNotIn("did not name the author", done.stderr)
        turns = [(r["text"], r["author"]) for r in found if r["source"] == "dispatch-turn"]
        self.assertEqual(turns, [("I'm getting super excited.", OWNER)])  # the other author's is left out

    def test_every_sami_said_call_was_recorded(self):
        """Each sami-said row of calls.json was called and served in a read of this class, matched by its method, the
        route template that check names and its exact set of query keys, and no call of those reads is outside the
        rows. A read whose test did not run (a run with -k) is made here first, so a run that called nothing cannot
        pass."""
        self.assertTrue(INVENTORY, f"{dispatch_v2_routes.CALLS} holds no sami-said row")
        for name, read in (("the anchor", self.read_anchor), ("the message author", self.read_message_authors)):
            if name not in RECORDED:
                read()
        missing, outside = inventory_gaps(INVENTORY, RECORDED)
        self.assertEqual(missing, [])
        self.assertEqual(outside, [])

    def test_the_fake_answers_what_production_refuses_as_production_does(self):
        """The fake's own control: a query key its route does not declare gets production's 400 answer, and a path
        production does not serve gets 404."""
        def get(path: str) -> tuple[int, dict]:
            req = urllib.request.Request(f"http://127.0.0.1:{self.server.server_port}{path}",
                                         headers={"Authorization": "Bearer test-token"})
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return resp.status, json.loads(resp.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())

        FakeDispatch.calls = []  # a list of this test's own, not the last read's
        production = json.loads((dispatch_v2_routes.DATA / "query-key-unknown.json").read_text())
        self.assertEqual(get("/api/v2/issues?updated_since=2026-11-30T00:00:00Z"), (400, production))
        status, body = get(f"/api/v2/issues/{NEWEST}/events?order=desc&limit=1")
        self.assertEqual((status, body["code"], body["key"]), (400, "QUERY_KEY_UNKNOWN", "order"))
        self.assertEqual(get(f"/api/v2/issues/{NEWEST}/artifacts/spec-md/text")[0], 404)
        self.assertEqual([(c.route, c.status) for c in FakeDispatch.calls], [(None, 400), (None, 400), (None, 404)])


# sami-said loaded as a module, so a test calls recent_event and reads the rows api_list returns it. Its dataclasses
# need it in sys.modules while it loads.
LOADER = importlib.machinery.SourceFileLoader("sami_said", str(SCRIPT))
SAID = sys.modules[LOADER.name] = importlib.util.module_from_spec(importlib.util.spec_from_loader(LOADER.name, LOADER))
LOADER.exec_module(SAID)
CUT = "2026-12-01T05:06:07.123456+00:00"  # an instant with a `+`, which the query must carry as a `+`
EVERY = range(1, 100)  # the read numbers of a list that changes on every read
SS1 = next(r for r in INVENTORY if r["id"] == "SS1")  # the issues list recent_event reads, and the members it uses
# A row of production's issues list (scripts/tests/dispatch_v2/lists.json).
ISSUE_ROW = json.loads((dispatch_v2_routes.DATA / "lists.json").read_text())["issues"]["items"][0]


class DispatchWholeList(DispatchRun):
    """api_list reads a whole list at one cut, here
    the fake's issues list as recent_event reads it (SS1): three pages at the route's largest limit, which can change
    during a read (MOVES, DROPS), name an instant in the Dispatch-As-Of header of each read's first page (CUT), and
    answer a later page at that cut without the members a Dispatch-As-Of-Absent header in production's form names
    (ABSENT) or with a refusal (REFUSE). recent_event passes api_list the members it uses, which calls.json names as
    SS1's `uses`."""

    def read(self, moves: Container[int] = (), drops: Container[int] = (), cut: str | None = None,
             absent: str | None = None, refuse: dict | None = None,
             issues: list[dict] | None = None) -> tuple[list[dict], list[str], object]:
        """The rows api_list returns recent_event for the issues list of its first lookback, the keys that list holds,
        and the `uses` recent_event passes api_list. ISSUES: the list's rows (issue_rows by default)."""
        kept, FakeDispatch.issues = FakeDispatch.issues, issues or issue_rows(datetime.now(UTC))
        keys = [i["key"] for i in FakeDispatch.issues]
        FakeDispatch.moves, FakeDispatch.drops, FakeDispatch.cut = moves, drops, cut
        FakeDispatch.absent, FakeDispatch.refuse = absent, refuse
        FakeDispatch.reads, FakeDispatch.calls = 0, []
        cfg = SAID.DispatchConfig(url=f"http://127.0.0.1:{self.server.server_port}", token="test-token")
        table = dispatch_v2_routes.cut_routes() if cut else dispatch_v2_routes.routes()
        lists, api_list = [], SAID.api_list

        def recording(*args, **kwargs):
            rows = api_list(*args, **kwargs)
            lists.append((rows, args[4] if len(args) > 4 else kwargs.get("uses")))
            return rows

        try:
            with mock.patch.object(SAID, "api_list", recording), \
                    mock.patch.object(dispatch_v2_routes, "routes", lambda: table):
                SAID.recent_event(cfg, datetime.now(UTC))
        finally:
            FakeDispatch.issues, FakeDispatch.moves, FakeDispatch.drops = kept, (), ()
            FakeDispatch.cut, FakeDispatch.absent, FakeDispatch.refuse = None, None, None
        self.assertEqual(len(lists), 1, "recent_event read the issues list of more than its first lookback")
        return lists[0][0], keys, lists[0][1]

    def pages(self) -> list[dict]:
        """The query of each page of the issues list the last read asked for."""
        return [c.query for c in FakeDispatch.calls if c.route == "/api/v2/issues"]

    def test_api_list_a_row_moved_in_the_first_read_only_is_read_once_after_a_second_read(self):
        got, keys, _ = self.read(moves=(1,))
        self.assertEqual(sorted(r["key"] for r in got), sorted(keys))
        self.assertEqual(FakeDispatch.reads, 2)

    def test_api_list_a_row_moved_on_every_read_fails_after_three_reads(self):
        with self.assertRaises(RuntimeError) as e:
            self.read(moves=EVERY)
        self.assertEqual(FakeDispatch.reads, 3)
        total = len(issue_rows(datetime.now(UTC)))
        failed = f"GET /api/v2/issues: none of 3 reads held each row once: total {total}, {total - 1} distinct keys"
        self.assertEqual(str(e.exception), failed)
        # The program's run fails as a failed read of Dispatch fails: no Dispatch row, --dispatch FAILED, status 1.
        FakeDispatch.moves, FakeDispatch.reads = EVERY, 0
        try:
            done, found = self.run_with(None, issues=issue_rows(datetime.now(UTC)))
        finally:
            FakeDispatch.moves = ()
        self.assertEqual((done.returncode, FakeDispatch.reads, self.dispatch_rows(found)), (1, 3, []), done.stderr)
        lines = done.stderr.splitlines()
        self.assertIn("sami-said: --dispatch FAILED, so no Dispatch rows are listed and dispatch-turn authors are "
                      f"unchecked: {failed}", lines)
        self.assertEqual(lines[-1], "sami-said: --dispatch FAILED: Dispatch was not read, so its rows are missing, not "
                                    "absent; exit status 1")

    def test_api_list_the_cut_of_the_first_page_is_sent_on_every_later_page(self):
        got, keys, _ = self.read(cut=CUT)
        self.assertEqual(sorted(r["key"] for r in got), sorted(keys))
        self.assertEqual([q.get("as_of") for q in self.pages()], [None, CUT, CUT])
        got, keys, _ = self.read()
        self.assertEqual(sorted(r["key"] for r in got), sorted(keys))
        self.assertEqual(len(self.pages()), 3)
        self.assertFalse([q for q in self.pages() if "as_of" in q])

    def test_api_list_a_row_that_leaves_before_the_readers_place_is_read_again(self):
        # No key repeats in the first read, and the rows it keeps (the dropped row, not the row that moved up onto the
        # first page) equal the last page's `total`: only that `total`, one less than the first page's, shows it.
        got, keys, _ = self.read(drops=(1,))
        del keys[FakeDispatch.DROPPED_AT]
        self.assertEqual(sorted(r["key"] for r in got), sorted(keys))
        self.assertEqual(FakeDispatch.reads, 2)

    def test_api_list_a_cut_that_leaves_out_a_member_or_is_refused_is_read_again_at_the_present(self):
        used = "updated_at"
        self.assertIn(used, SS1["uses"])
        for fault in ("absent", "AS_OF_NOT_SERVED", "INVALID_AS_OF", "QUERY_KEY_UNKNOWN"):
            with self.subTest(fault=fault):
                # /items/*/updated_at, in production's form; QUERY_KEY_UNKNOWN names `as_of`, as a pod of the release
                # before, which does not declare it, refuses it.
                absent, refuse = (absent_header(used), None) if fault == "absent" else (None, cut_refusal(fault))
                got, keys, _ = self.read(cut=CUT, absent=absent, refuse=refuse)
                self.assertEqual(sorted(r["key"] for r in got), sorted(keys))
                self.assertEqual([r["key"] for r in got if not set(SS1["uses"]) <= set(r)], [])
                self.assertEqual(FakeDispatch.reads, 2)
                # The first read's second page, at the cut; then the whole list again at the present.
                pages = [(c.query.get("as_of"), c.status) for c in FakeDispatch.calls if c.route == "/api/v2/issues"]
                self.assertEqual(pages, [(None, 200), (CUT, 400 if refuse else 200), (None, 200), (None, 200),
                                         (None, 200)])

    def test_api_list_a_query_key_unknown_naming_another_key_fails_the_read(self):
        self.assertEqual(REFUSAL["key"], "updated_since")  # production's answer as it is: not the cut's `as_of`
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.read(cut=CUT, refuse=REFUSAL)
        self.assertEqual(e.exception.code, 400)
        self.assertEqual(FakeDispatch.reads, 1)  # not read again
        pages = [(c.query.get("as_of"), c.status) for c in FakeDispatch.calls if c.route == "/api/v2/issues"]
        self.assertEqual(pages, [(None, 200), (CUT, 400)])

    def test_api_list_a_cut_that_leaves_out_only_unused_members_is_kept(self):
        absent = captured_absent()  # production's: /items/*/components/ids,/items/*/components/unknown
        self.assertEqual(absent, "/items/*/components/ids,/items/*/components/unknown")
        self.assertNotIn("components", SS1["uses"])
        issues = [{**i, "components": {"ids": [f"component-{i['key']}"], "unknown": []}}
                  for i in issue_rows(datetime.now(UTC))]
        got, keys, _ = self.read(cut=CUT, absent=absent, issues=issues)
        self.assertEqual([r["key"] for r in got], keys)  # every row once, in the list's order
        self.assertEqual(FakeDispatch.reads, 1)
        self.assertEqual([q.get("as_of") for q in self.pages()], [None, CUT, CUT])
        # The later pages' rows, kept at the cut, lack only the components' members, which recent_event does not use.
        limit = BOUNDS["/api/v2/issues"][1]
        self.assertEqual(got[:limit], issues[:limit])
        self.assertEqual(got[limit:], [{**i, "components": {}} for i in issues[limit:]])

    def test_every_list_read_by_offset_sends_the_cut(self):
        """sami-said's run again (as DispatchCalls runs it, which reads each list sami-said reads by offset) against the
        fake with an instant on each first page of its issues list (CUT) and `as_of` declared on each route that a row
        of calls.json reads at one cut (cut_routes): each `at_cut` row of sami-said is recorded with a first page and a
        later page, each later page sends its read's instant, and recent_event passes api_list the row's `uses`."""
        rows = [r for r in INVENTORY if r.get("at_cut")]
        self.assertEqual([r["id"] for r in rows], ["SS1"])
        table = dispatch_v2_routes.cut_routes()
        FakeDispatch.cut, FakeDispatch.reads = CUT, 0
        try:
            with mock.patch.object(dispatch_v2_routes, "routes", lambda: table):
                done, found = self.run_with(None)
        finally:
            FakeDispatch.cut = None
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.dispatch_rows(found), DISPATCH_ROWS)
        self.assertEqual(FakeDispatch.reads, 1)  # one read of the list: CUT is the instant of each later page's read
        for row in rows:
            pages = [c for c in FakeDispatch.calls if c.signature in signatures(row)]
            self.assertEqual([c.signature for c in pages if c.query.get("offset") == "0"], [signature(row)])
            later = [(c.query.get("as_of"), c.status) for c in pages if c.query.get("offset") != "0"]
            self.assertTrue(later, [c.query for c in pages])
            self.assertEqual(later, [(CUT, 200)] * len(later))
        _, _, uses = self.read(cut=CUT)
        self.assertIsNotNone(uses, "recent_event passes api_list no `uses`")
        self.assertEqual(sorted(uses), SS1["uses"])

    def test_a_cut_that_leaves_out_every_unused_member_changes_no_output(self):
        """SS1's `uses` holds every member sami-said reads. --dispatch runs twice over DispatchCalls's anchor read
        (NEWEST, whose newest event is the head of the log, on the last page of the issues list; DECOY, whose event is
        older, on the first), its rows production's issue row (lists.json) with their own keys and times: against the
        whole list, and against the fake with an instant on each first page (CUT) whose later pages at it leave out
        every member outside SS1's `uses`, each named in Dispatch-As-Of-Absent. sami-said reads the list once, at the
        cut, requests the events of the same issue as against the whole list (NEWEST), and prints the same: a member
        it reads that SS1 leaves out changes the issue whose events it requests, what it prints, or fails its run. Its
        output does not name that issue, so each run's events request is read from the fake's calls: where SS1 and
        sami-said both leave out `updated_at`, the cut leaves NEWEST's row without its time, sami-said requests DECOY's
        events, and its output stays the same."""
        issues = [{**ISSUE_ROW, **i} for i in issue_rows(datetime.now(UTC))]
        unused = sorted(set(ISSUE_ROW) - set(SS1["uses"]))
        self.assertTrue(unused)
        events = [dict(e, issue_key=DECOY) if e["id"] == DECOY_EVENT else e for e in FakeDispatch.events]

        def anchor() -> list[str]:
            """The events path that the last run requested: the issue it took as its anchor."""
            return [c.path for c in FakeDispatch.calls if c.route == "/api/v2/issues/{key}/events"]

        whole, _ = self.run_with(None, events, issues=issues)
        whole_anchor = anchor()
        table = dispatch_v2_routes.cut_routes()
        FakeDispatch.cut, FakeDispatch.absent, FakeDispatch.reads = CUT, absent_header(*unused), 0
        try:
            with mock.patch.object(dispatch_v2_routes, "routes", lambda: table):
                cut, _ = self.run_with(None, events, issues=issues)
                cut_anchor = anchor()
        finally:
            FakeDispatch.cut, FakeDispatch.absent = None, None
        self.assertEqual(whole.returncode, 0, whole.stderr)
        self.assertEqual(whole_anchor, [f"/api/v2/issues/{NEWEST}/events"])  # NEWEST, on the last page
        self.assertEqual(FakeDispatch.reads, 1)  # one read of the list, at the cut
        pages = [(c.query.get("as_of"), c.status) for c in FakeDispatch.calls if c.route == "/api/v2/issues"]
        self.assertEqual(pages, [(None, 200), (CUT, 200), (CUT, 200)])
        self.assertEqual((cut.returncode, cut.stdout), (whole.returncode, whole.stdout), cut.stderr)
        self.assertEqual(cut_anchor, whole_anchor)  # the same issue's events, from a row the cut answered


if __name__ == "__main__":
    unittest.main()
