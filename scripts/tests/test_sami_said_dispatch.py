#!/usr/bin/env python3
"""scripts/sami-said --dispatch against a local fake of Dispatch's routes: GET /api/v2/issues
(three pages, by limit and offset), /api/v2/issues/<key>/events, /api/v2/messages/<id> and the event
feed on the GET /ws/live socket. The fake runs dispatch_v2_routes.check on each /api/v2 call,
records it, and answers what production refuses as production does: an undeclared query key with
400 QUERY_KEY_UNKNOWN (dispatch_v2/query-key-unknown.json), a route it does not serve with 404.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import importlib.machinery
import importlib.util
import json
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
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dispatch_v2_routes  # noqa: E402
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
from test_sami_said import LANE, LEAD, SCRIPT, TYPED, UTC, Store, at, rows, run, stamp  # noqa: E402


WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
SAMI_SAID = json.loads((dispatch_v2_routes.DATA / "sami-said.json").read_text())
REFUSAL = json.loads((dispatch_v2_routes.DATA / "query-key-unknown.json").read_text())
SERVED = {
    "/api/v2/issues": ("serve_issues", {"updated_from", "limit", "offset"}),
    "/api/v2/issues/{key}/events": ("serve_events", {"sort", "limit", "offset"}),
    "/api/v2/messages/{id}": ("serve_message", {"session"}),
}
NEWEST = "DEMO-1157"
DECOY = "DEMO-2000"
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
    issues: list[dict] = []
    messages: dict[str, tuple[str, dict]] = {}
    calls: list[Call] = []
    seen: list[str] = []
    subscribes: list[dict] = []
    pongs: list[bytes] = []
    faults: list[str] = []
    mode: str | None = None
    BREAK_AFTER = frozenset({303, 307})
    PAUSE_S = 4.0
    cut: str | None = None
    moves: Container[int] = ()
    drops: Container[int] = ()
    absent: str | None = None
    refuse: dict | None = None
    reads = 0
    DROPPED_AT = 1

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
            pass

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
        start = since if since <= head else head
        self.ws_send(0x9, b"are you there")
        self.send_frame({"type": "heartbeat"})
        self.send_frame({"type": "snapshot", "sub": "pipeline", "body": {}})
        self.send_frame({"type": "events_start", "sub": sub["sub"], "since": str(start), "replay_complete": since <= head})
        if self.mode == "dead":
            return self.ws_close(1012)
        backlog = [e for e in self.events if e["id"] > start]
        for n, e in enumerate(backlog, 1):
            frame = json.dumps({"type": "event", "sub": sub["sub"], "id": str(e["id"]), "event": e}).encode()
            if n == 2:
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
        event(305, at(40), "user_state.updated", {"login": OWNER, "pins": ["x" * 70_000]}),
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
RECORDED: dict[str, list[Call]] = {}


class DispatchOption(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        base = Path(cls.tmp.name)
        cls.root = base / "agent"
        Store(cls.root)
        cls.server, cls.env = start_dispatch(base)
        cls.rows = rows(cls.root, "--dispatch", "--dispatch-user", OWNER, env=cls.env)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.tmp.cleanup()

    def test_dispatch_rows_are_labelled_and_windowed(self):
        found = [(r["source"], r["text"]) for r in self.rows if r["source"].startswith("DISPATCH")]
        self.assertEqual(found, DISPATCH_ROWS)

    def test_dispatch_rows_carry_refs_and_context(self):
        comment = next(r for r in self.rows if r["source"] == "DISPATCH comment")
        self.assertEqual(comment["ref"], "DEMO-1157/comment/8dbb79ac-7e38-47e5-8913-e5f673adaa8b")
        self.assertEqual(comment["context"], "reply to ask: Does Lean start on each edge when its two ends agree?")
        answer = next(r for r in self.rows if r["source"] == "DISPATCH answer")
        self.assertEqual(answer["ref"], "DEMO-1157/ask/d3a51496-e7ed-4044-864a-0205e8d61e88")
        self.assertEqual(answer["session"], LEAD)
        self.assertEqual(answer["title"], "🎼 ORCH: orchestration lead")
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
        self.assertEqual(FakeDispatch.faults, [])
        self.assertEqual({s["sub"] for s in FakeDispatch.subscribes}, {"sami-said"})
        self.assertIn(b"are you there", FakeDispatch.pongs)
        self.assertIn(b"mid-message", FakeDispatch.pongs)

    def dispatch_rows_with(self, *args: str, **env: str) -> list[tuple[str, str]]:
        found = rows(self.root, "--dispatch", *args, env={**self.env, **env})
        return [(r["source"], r["text"]) for r in found if r["source"].startswith("DISPATCH")]

    def overlay(self, user: str) -> str:
        """A DOTFILES_DIR whose private overlay's env.sh names USER as SAMI_SAID_DISPATCH_USER."""
        dot = Path(tempfile.mkdtemp(dir=self.tmp.name))
        (dot / ".secrets" / "dotfiles").mkdir(parents=True)
        (dot / ".secrets" / "dotfiles" / "env.sh").write_text(f"SAMI_SAID_DISPATCH_USER={user}\n", encoding="utf-8")
        return str(dot)

    def test_the_overlay_names_the_dispatch_user(self):
        self.assertEqual(self.dispatch_rows_with(DOTFILES_DIR=self.overlay(OWNER), SAMI_SAID_DISPATCH_USER=""),
                         DISPATCH_ROWS)
        other = self.dispatch_rows_with(DOTFILES_DIR=self.overlay(OTHER_AUTHOR), SAMI_SAID_DISPATCH_USER="")
        self.assertNotEqual(other, DISPATCH_ROWS, "another overlay user lists the same rows, so the check above cannot fail")

    def test_the_callers_dispatch_user_wins_over_the_overlay(self):
        overlay = self.overlay(OTHER_AUTHOR)
        self.assertEqual(self.dispatch_rows_with("--dispatch-user", OWNER, DOTFILES_DIR=overlay, SAMI_SAID_DISPATCH_USER=""),
                         DISPATCH_ROWS)
        self.assertEqual(self.dispatch_rows_with(DOTFILES_DIR=overlay, SAMI_SAID_DISPATCH_USER=OWNER), DISPATCH_ROWS)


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
        last = event(310, at(55), "comment.created", {"id": "c-head", "body": "the head"}, actor=OTHER_AUTHOR)
        done, found = self.run_with(None, FakeDispatch.events[:-1] + [last])
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.dispatch_rows(found), DISPATCH_ROWS)
        self.assertEqual(self.resumes(), ["110"])

    def test_with_no_head_silence_ends_the_read(self):
        done, found = self.run_with("no-head", FakeDispatch.events[:-1])
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.dispatch_rows(found), DISPATCH_ROWS)
        self.assertEqual(self.resumes(), ["0"])

    def test_a_long_log_whose_tail_starts_inside_the_window_fails_loudly(self):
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
        self.assertIn(TYPED, [r["text"] for r in found])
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


SAMI_MESSAGE = "407cb29c-fcc3-406e-8fd8-ecc6d9076ba4"
OTHER_MESSAGE = "99999999-0000-4000-8000-000000000000"
DECOY_EVENT = 150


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
        done, found = self.read_anchor()
        self.assertEqual(done.returncode, 0, done.stderr)
        limit = BOUNDS["/api/v2/issues"][1]
        keys = [i["key"] for i in FakeDispatch.issues]
        self.assertEqual(((len(keys) - 1) // limit, keys.index(NEWEST) // limit, keys.index(DECOY) // limit), (2, 2, 0))
        pages = [c for c in RECORDED["the anchor"] if c.route == "/api/v2/issues"]
        self.assertEqual([(c.query.get("limit"), c.query.get("offset"), c.status) for c in pages],
                         [(str(limit), str(n * limit), 200) for n in range(3)])
        events = [(c.path, c.query, c.status) for c in RECORDED["the anchor"]
                  if c.route == "/api/v2/issues/{key}/events"]
        self.assertEqual(events, [(f"/api/v2/issues/{NEWEST}/events", {"sort": "-seq", "limit": "1"}, 200)])
        self.assertEqual(self.resumes(), [str(310 - 200)])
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
        self.assertEqual(turns, [("I'm getting super excited.", OWNER)])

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

        FakeDispatch.calls = []
        table = dispatch_v2_routes.refusal_routes(REFUSAL["declared"])
        with mock.patch.object(dispatch_v2_routes, "routes", return_value=table):
            self.assertEqual(get("/api/v2/issues?updated_since=2026-11-30T00:00:00Z"), (400, REFUSAL))
            status, body = get(f"/api/v2/issues/{NEWEST}/events?order=desc&limit=1")
            self.assertEqual((status, body["code"], body["key"]), (400, "QUERY_KEY_UNKNOWN", "order"))
            self.assertEqual(get(f"/api/v2/issues/{NEWEST}/artifacts/spec-md/text")[0], 404)
        self.assertEqual([(c.route, c.status) for c in FakeDispatch.calls], [(None, 400), (None, 400), (None, 404)])


LOADER = importlib.machinery.SourceFileLoader("sami_said", str(SCRIPT))
SAID = sys.modules[LOADER.name] = importlib.util.module_from_spec(importlib.util.spec_from_loader(LOADER.name, LOADER))
LOADER.exec_module(SAID)
CUT = "2026-12-01T05:06:07.123456+00:00"
EVERY = range(1, 100)
SS1 = next(r for r in INVENTORY if r["id"] == "SS1")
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
        got, keys, _ = self.read(drops=(1,))
        del keys[FakeDispatch.DROPPED_AT]
        self.assertEqual(sorted(r["key"] for r in got), sorted(keys))
        self.assertEqual(FakeDispatch.reads, 2)

    def test_api_list_a_cut_that_leaves_out_a_member_or_is_refused_is_read_again_at_the_present(self):
        used = "updated_at"
        self.assertIn(used, SS1["uses"])
        for fault in ("absent", "AS_OF_NOT_SERVED", "INVALID_AS_OF", "QUERY_KEY_UNKNOWN"):
            with self.subTest(fault=fault):
                absent, refuse = (absent_header(used), None) if fault == "absent" else (None, cut_refusal(fault))
                got, keys, _ = self.read(cut=CUT, absent=absent, refuse=refuse)
                self.assertEqual(sorted(r["key"] for r in got), sorted(keys))
                self.assertEqual([r["key"] for r in got if not set(SS1["uses"]) <= set(r)], [])
                self.assertEqual(FakeDispatch.reads, 2)
                pages = [(c.query.get("as_of"), c.status) for c in FakeDispatch.calls if c.route == "/api/v2/issues"]
                self.assertEqual(pages, [(None, 200), (CUT, 400 if refuse else 200), (None, 200), (None, 200),
                                         (None, 200)])

    def test_api_list_a_query_key_unknown_naming_another_key_fails_the_read(self):
        self.assertEqual(REFUSAL["key"], "updated_since")
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.read(cut=CUT, refuse=REFUSAL)
        self.assertEqual(e.exception.code, 400)
        self.assertEqual(FakeDispatch.reads, 1)
        pages = [(c.query.get("as_of"), c.status) for c in FakeDispatch.calls if c.route == "/api/v2/issues"]
        self.assertEqual(pages, [(None, 200), (CUT, 400)])

    def test_api_list_a_cut_that_leaves_out_only_unused_members_is_kept(self):
        absent = captured_absent()
        self.assertEqual(absent, "/items/*/components/ids,/items/*/components/unknown")
        self.assertNotIn("components", SS1["uses"])
        issues = [{**i, "components": {"ids": [f"component-{i['key']}"], "unknown": []}}
                  for i in issue_rows(datetime.now(UTC))]
        got, keys, _ = self.read(cut=CUT, absent=absent, issues=issues)
        self.assertEqual([r["key"] for r in got], keys)
        self.assertEqual(FakeDispatch.reads, 1)
        self.assertEqual([q.get("as_of") for q in self.pages()], [None, CUT, CUT])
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
        self.assertEqual(FakeDispatch.reads, 1)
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
        self.assertEqual(whole_anchor, [f"/api/v2/issues/{NEWEST}/events"])
        self.assertEqual(FakeDispatch.reads, 1)
        pages = [(c.query.get("as_of"), c.status) for c in FakeDispatch.calls if c.route == "/api/v2/issues"]
        self.assertEqual(pages, [(None, 200), (CUT, 200), (CUT, 200)])
        self.assertEqual((cut.returncode, cut.stdout), (whole.returncode, whole.stdout), cut.stderr)
        self.assertEqual(cut_anchor, whole_anchor)


if __name__ == "__main__":
    unittest.main()
