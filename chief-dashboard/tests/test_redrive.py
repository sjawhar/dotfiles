"""dispatch-check's re-drive: an executor, a message and a time to acknowledge by, for each row that waits on us.

The measurement these tests hold in place (2026-10-29): the 13:10Z board check printed 15 rows Sami had answered that
no session had executed, the oldest 8 d 17 h; a person cleared every one of them by hand in 13 minutes at 13:23Z; and
the 17:10Z check printed the same 12 INFRA rows. Printing does not move the count, so each of these tests asserts
that something left the tool: a message, a recorded time, or a named row nobody can take.
"""

from __future__ import annotations

import json
import re
import sys
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from chief_dashboard import dispatch_check as dc
from chief_dashboard import redrive, sources
from test_dispatch_check import DEAD, LIVE, NOW, SAMI, FakeDispatch, ev, found, issue, no_prs, session

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "tests"))
from non_utf8_name import process_named  # noqa: E402 - found through the path above

ASKER = "01a1asker-000-0000-0000-00000000"[:8] + "-0000-0000-0000-000000000000"
LEAD = "01a1lead-0000-0000-0000-000000000000"
OFF_ROSTER = "01a15237-75c3-7321-befb-e6e1cc57a948"  # taken off the lead roster on 2026-10-29
CTRL = "01a1ctrl-0000-0000-0000-000000000000"
ARCH = "01a1arch-0000-0000-0000-000000000000"
ROLE = "legion-bet-bet-9-architect"  # the architect of BET-9 in the deployment whose project token is `bet`
COACH_AND_CONTROLLER = {"BET-59": {"project": "BET", "lead": {"title": "SPEEDCOACH", "session": LEAD}},
                        "BET-83": {"project": "BET", "lead": {"title": "Legion controller · BET", "session": CTRL}}}


class Sent(list):
    """A stand-in for the Envoy hub: records each send and reports it delivered."""

    def __call__(self, sid, message, idempotency_key, source="human"):
        self.append({"to": sid, "message": message, "key": idempotency_key, "source": source})
        return {"recipient": sid}


class Hub:
    """A stand-in for the Envoy hub's publish route, on a real local port. A role publish gets the answer the test
    gave its role, as the listener answers one: 200 naming the live holder or the stopped session it handed the message
    to, or 202 keeping it for the role's next holder. A role with no answer gets the listener's 404, which keeps
    nothing. `got` is each request: its path and its JSON body."""

    def __init__(self) -> None:
        self.answers: dict[str, tuple[int, dict]] = {}
        self.got: list[dict] = []


@pytest.fixture(autouse=True)
def no_real_hub(tmp_path, monkeypatch):
    """No test reaches the machine's own Envoy hub: the config is a file that does not exist, and the session that
    runs the tests is not the caller a publish names."""
    monkeypatch.setattr(sources, "ENVOY_CONFIG", tmp_path / "no-envoy.json")
    for name in sources.SESSION_MARKERS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def hub(tmp_path, monkeypatch):
    state = Hub()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state.got.append({"path": self.path, **body})
            role = str(body.get("topic", "")).removeprefix("notifications.role.")
            code, answer = state.answers.get(role, (404, {"error": f"no live holder for role {role}; nothing was kept",
                                                          "reason": "unclaimed"}))
            data = json.dumps(answer).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=lambda: srv.serve_forever(poll_interval=0.01), daemon=True).start()
    config = tmp_path / "envoy.json"
    config.write_text(json.dumps({"envoy": {"url": f"http://127.0.0.1:{srv.server_port}"}}))
    monkeypatch.setattr(sources, "ENVOY_CONFIG", config)
    yield state
    srv.shutdown()
    srv.server_close()


def driver(tmp_path, sent=None, *, dry_run=False, ack_minutes=60, panes=None, screen="") -> redrive.Driver:
    return redrive.Driver(redrive.Ledger.load(tmp_path / "redrive.json"), send=sent if sent is not None else Sent(),
                          ack_minutes=ack_minutes, dry_run=dry_run,
                          locate=(panes or {}).get, tmux=lambda *a, **k: screen)


def architect(sid: str, key: str, machine: str | None = "legion-bet-daemon") -> dict:
    """A Legion architect's session as Dispatch records it on its claim: its title, and the machine the sessions of
    its deployment register from."""
    a = session(sid, f"Legion architect · {key}")
    if machine:
        a["origin"]["machine"] = machine
    return a


def answered(key: str = "BET-1", ask_id: str = "q1", hours: float = 60, author=None, live=(LIVE,), extra=(),
             **kw) -> FakeDispatch:
    """An issue carrying one ask of Sami's that no session followed, with the ask node AUTHOR opened. EXTRA is the
    events that came after his answer."""
    events = [ev("ask.answered", SAMI, hours, id=ask_id, question="Do we ship the gate?",
                 author=author, answer={"selected": ["Approve"], "text": "Ship it"}), *extra]
    nodes = {ask_id: {"ask": {"id": ask_id, "author": author}, "replies": []}}
    return FakeDispatch([issue(key, status="backlog", events=events, **kw)], nodes=nodes, live=live)


def legion_tree(author=None, live=(LEAD, CTRL), machine: str | None = "legion-bet-daemon") -> FakeDispatch:
    """BET-10, a child with no claim of its own, under BET-9, a Legion root whose architect claims it. The architect's
    pod is released: Dispatch does not list its session and no pane on this box runs it."""
    api = answered("BET-10", author=author, parent="BET-9", live=live)
    api.issues["BET-9"] = issue("BET-9", labels=["legion"], claim=architect(ARCH, "BET-9", machine))
    return api


def run(api, drive, scope=None, streams=None, now=NOW, owner=None) -> list[str]:
    return dc.run(api, scope or dc.Scope("BET"), no_prs, [p["key"] for p in api.projects()], streams or {}, now,
                  owner, drive)


def drive_of(lines: list[str]) -> list[str]:
    """What the re-drive did with each row, without the owner the line also carries."""
    return [ln.split(" | drive")[1].split(" | owner: ")[0] for ln in lines if " | drive" in ln]


def test_an_answered_ask_goes_to_the_session_that_asked_with_a_time_to_answer_by(tmp_path):
    sent = Sent()
    api = answered(author=session(LIVE, "PIPE: task pipeline"))
    lines = run(api, driver(tmp_path, sent))

    assert len(sent) == 1 and sent[0]["to"] == LIVE
    assert sent[0]["source"] == "agent"  # the chief's tool carries Sami's answer; it is not Sami
    assert sent[0]["key"] == "redrive:BET-1|ask|q1:1"
    body = sent[0]["message"]
    assert 'His answer: "Approve Ship it"' in body
    assert "2d 12h" in body  # how long it has been unexecuted
    assert "https://dispatch.test/issues/BET-1/asks/q1" in body
    assert "Acknowledge by 2026-10-25T13:00:00Z, in 1h 0m" in body
    assert "1. that you have it," in body and "3. when it is done." in body
    assert drive_of(lines) == [f" 1: PIPE: task pipeline ({LIVE}); sent; acknowledge by 2026-10-25T13:00:00Z"]
    rows = redrive.Ledger.load(tmp_path / "redrive.json").rows
    assert rows["BET-1|ask|q1"]["due"] == "2026-10-25T13:00:00Z"
    assert rows["BET-1|ask|q1"]["attempts"] == [
        {"at": "2026-10-25T12:00:00Z", "executor": LIVE, "name": "PIPE: task pipeline",
         "due": "2026-10-25T13:00:00Z", "delivered": True}]


def test_a_row_is_driven_once_inside_its_time_and_again_past_it_and_the_count_is_reported(tmp_path):
    """The number to drive to zero is PAST-ACK, not the raw waiting count."""
    sent = Sent()
    api = answered(author=session(LIVE, "PIPE"))
    first = run(api, driver(tmp_path, sent))
    assert "0 PAST-ACK" in first[-1] and len(sent) == 1

    inside = run(api, driver(tmp_path, sent), now=NOW + timedelta(minutes=30))
    assert len(sent) == 1, "a second run inside the time must not send again"
    assert drive_of(inside) == [f": PIPE ({LIVE}) was sent this 12:00Z, acknowledgement due 13:00Z, in 30m"]
    assert "0 PAST-ACK" in inside[-1]

    past = run(api, driver(tmp_path, sent), now=NOW + timedelta(minutes=95))
    assert len(sent) == 2, "past its time the row is driven again"
    assert sent[1]["key"] == "redrive:BET-1|ask|q1:2"
    assert "This is drive 2 of this row. Drive 1 got no reply in its thread." in sent[1]["message"]
    assert found(past, "PAST-ACK") == [
        "BET-1 ask q1: no reply in its thread 35m after the time set (2026-10-25T13:00:00Z); 1 drive(s) since "
        "2026-10-25T12:00:00Z; BET-1 answer \"Approve Ship it\" to: Do we ship the gate? (sami, 2d 13h ago; "
        "no event from t"]
    assert "1 PAST-ACK" in past[-1]


def test_a_row_nothing_can_take_is_named_not_dropped(tmp_path):
    """A check that cannot report its own non-match is the defect this whole day was about: when the re-drive
    matches nothing, every row it could not place is printed and counted."""
    sent = Sent()
    api = answered(author=None)  # no asking session, no claim on the issue, no stream
    lines = run(api, driver(tmp_path, sent))

    assert sent == [], "nothing is invented to send to"
    assert found(lines, "NO-EXECUTOR") == [
        "BET-1 ask q1 has waited 2d 12h and nothing can take it: no session opened it, no session claims the issue, "
        "and no stream of BET names a lead. Place it by hand (https://dispatch.test/issues/BET-1/asks/q1); "
        "BET-1 answer \"Approve Ship it\" to: Do we ship the gate? (sami, 2d 12h ago; no event from t"]
    assert "1 NO-EXECUTOR" in lines[-1]
    assert drive_of(lines) == [": NO EXECUTOR (no session opened it, no session claims the issue, and no stream of "
                               "BET names a lead)"]
    # It is remembered, so the next run does not start its clock over.
    assert redrive.Ledger.load(tmp_path / "redrive.json").rows["BET-1|ask|q1"]["due"] is None


def test_a_person_is_never_an_executor(tmp_path):
    """Executors are agent sessions. A claim a person holds is passed over for the stream's lead."""
    sent = Sent()
    api = answered(claim={"kind": "user", "id": "sami@theorem.dev"}, parent="BET-59", live=(LIVE, LEAD))
    api.issues["BET-59"] = issue("BET-59", status="backlog", labels=["stream"])
    streams = {"BET-59": {"project": "BET", "lead": {"title": "FRAC", "session": LEAD}}}
    lines = run(api, driver(tmp_path, sent), streams=streams)

    assert [s["to"] for s in sent] == [LEAD]
    assert "you lead stream BET-59, which BET-1 belongs to" in sent[0]["message"]
    assert "sami@theorem.dev" not in sent[0]["message"]
    assert drive_of(lines) == [f" 1: FRAC ({LEAD}); sent; acknowledge by 2026-10-25T13:00:00Z"]


def test_the_claim_holder_takes_it_when_no_session_opened_the_ask(tmp_path):
    sent = Sent()
    api = answered(author=None, claim=session(LIVE, "OWNER: the claim"))
    run(api, driver(tmp_path, sent))
    assert [s["to"] for s in sent] == [LIVE]
    assert "you claim BET-1" in sent[0]["message"]


def test_a_reply_in_a_comment_thread_goes_to_the_session_he_answered_before_the_stream_lead(tmp_path):
    """Sami replied under a live session's comment; the stream's scoreboard names another live session. The one he
    answered takes it: the lead has not read the thread (LINUX-1500, where the lead sat on it 34 minutes)."""
    sent = Sent()
    api = comment_reply_to(session(LIVE, "PIPE: task pipeline"), live=(LEAD, LIVE), parent="BET-59")
    api.issues["BET-59"] = issue("BET-59", status="backlog", labels=["stream"])
    streams = {"BET-59": {"project": "BET", "lead": {"title": "ORCH", "session": LEAD}}}
    lines = run(api, driver(tmp_path, sent), streams=streams)

    assert [s["to"] for s in sent] == [LIVE]
    assert "you wrote the comment he replied to" in sent[0]["message"]
    assert drive_of(lines) == [f" 1: PIPE: task pipeline ({LIVE}); sent; acknowledge by 2026-10-25T13:00:00Z"]


def gate_comment(hours: float = 15) -> dict:
    """GATE's acceptance of the item, on the issue and not in the ask's thread."""
    return ev("comment.created", session(OFF_ROSTER, "GATE: gateway"), hours, id="c1",
              body="the model gateway owner owns this, following the answer")


def test_a_claim_holder_that_acted_after_the_answer_takes_the_row_even_off_the_lead_roster(tmp_path):
    """INFRA-1168, 2026-11-07: the 13:27Z board printed NO-EXECUTOR although GATE had accepted the item in a comment
    at 2026-11-06T22:07:24Z and claimed the issue at 05:46:29Z. The session that opened the ask was dead and GATE is
    off the lead roster, so the claim was never read and the chief nearly sent the row to the session already on it."""
    sent = Sent()
    api = answered(author=session(DEAD, "ORCH: the session that asked"), claim=session(OFF_ROSTER, "GATE: gateway"),
                   live=(OFF_ROSTER,), extra=[gate_comment()])
    lines = run(api, driver(tmp_path, sent))

    assert found(lines, "NO-EXECUTOR") == []
    assert [s["to"] for s in sent] == [OFF_ROSTER]
    assert "you claim BET-1 and acted on it after he wrote" in sent[0]["message"]


def test_a_claim_held_by_a_dead_session_or_by_a_silent_off_roster_one_is_still_no_executor(tmp_path):
    """The two cases the rule above must not swallow: a claim is an executor only when its session is alive, and an
    off-roster session that did nothing after his answer has not taken the issue."""
    dead_claim = answered(author=None, claim=session(DEAD, "LANE: the claim"), live=(), extra=[gate_comment()])
    assert len(found(run(dead_claim, driver(tmp_path)), "NO-EXECUTOR")) == 1

    silent = answered(author=None, claim=session(OFF_ROSTER, "GATE: gateway"), live=(OFF_ROSTER,))
    assert len(found(run(silent, driver(tmp_path)), "NO-EXECUTOR")) == 1


def test_an_issue_under_no_stream_falls_back_to_the_project_s_lead(tmp_path):
    """The 2026-10-29 INFRA run: 7 of the 14 waiting rows hung off issues with no stream among their parents, so a
    stream-only rule placed none of them."""
    sent = Sent()
    api = answered(author=None, live=(LIVE, LEAD))
    streams = {"BET-59": {"project": "BET", "lead": {"title": "FRAC", "session": LEAD}}}
    run(api, driver(tmp_path, sent), streams=streams)
    assert [s["to"] for s in sent] == [LEAD]
    assert "you lead BET's stream BET-59 and nothing nearer the issue can take this" in sent[0]["message"]


@pytest.mark.parametrize(("machine", "role"), [("legion-bet-daemon", ROLE),
                                               ("legion-infra-daemon", "legion-infra-bet-9-architect")])
def test_a_child_s_row_goes_to_its_tree_s_released_architect_by_its_role_and_to_no_coach_or_controller(
        tmp_path, hub, machine, role):
    """A child of a Legion tree carries no claim of its own; its tree's claim names its architect. A released architect
    is not listed by Dispatch and runs in no pane here, and its Envoy role still reaches it: here the hub hands the
    message to the Legion daemon of its stopped session. The role names the deployment the architect's session runs
    in, which need not be the issue's project. The project's coach and its controller are live, and neither gets the
    row."""
    sent = Sent()
    hub.answers[role] = (200, {"recipient": ARCH})
    api = legion_tree(author=session(DEAD, "Legion implementer · BET-10"), machine=machine)
    lines = run(api, driver(tmp_path, sent), streams=COACH_AND_CONTROLLER)

    assert sent == [] and found(lines, "NO-EXECUTOR") == []
    assert [(g["path"], g["topic"], g["source"]) for g in hub.got] == [
        ("/v1/messages/publish", f"notifications.role.{role}", "agent")]
    assert "https://dispatch.test/issues/BET-10/asks/q1" in hub.got[0]["message"]
    rec = redrive.Ledger.load(tmp_path / "redrive.json").rows["BET-10|ask|q1"]
    assert (rec["executor"], rec["role"], rec["attempts"][-1]["delivered"]) == (role, True, True)


CHILD_ARCH = "01a1chld-0000-0000-0000-000000000000"
CHILD_ROLE = "legion-bet-bet-10-architect"  # the architect Legion runs for BET-10 itself, in the `bet` deployment


def own_architect_tree(author: dict, replied_to: bool = False) -> FakeDispatch:
    """legion_tree, but BET-10 has an architect of its own, as a Legion child has: Dispatch records it among the
    issue's role holders (GET /api/v1/issues/BET-10/role-holders), and BET-10 still carries no claim. That
    architect's pod is released, so Dispatch does not list its session. With REPLIED_TO, Sami's reply sits under
    AUTHOR's comment, in place of an ask AUTHOR opened."""
    if replied_to:
        events = [ev("comment.created", author, 3, id="c1", body="What I found"),
                  ev("comment.created", SAMI, 2, id="c2", reply_to="c1", thread_root_id="c1", body="Do it.")]
        api = FakeDispatch([issue("BET-10", status="backlog", events=events, parent="BET-9")], live=(LEAD, CTRL))
    else:
        api = answered("BET-10", author=author, parent="BET-9", live=(LEAD, CTRL))
    api.issues["BET-9"] = issue("BET-9", labels=["legion"], claim=architect(ARCH, "BET-9"))
    api.issues["BET-10"]["role_holders"] = [{"role": "architect", "session": CHILD_ARCH},
                                            {"role": "implementer", "session": DEAD}]
    return api


@pytest.mark.parametrize("api", [
    pytest.param(lambda: own_architect_tree(architect(CHILD_ARCH, "BET-10")), id="its architect opened the ask"),
    pytest.param(lambda: own_architect_tree(architect(CHILD_ARCH, "BET-10"), replied_to=True),
                 id="Sami replied to its architect's comment"),
    pytest.param(lambda: own_architect_tree(session(DEAD, "Legion implementer · BET-10")),
                 id="its implementer opened the ask"),
])
def test_a_child_with_its_own_architect_goes_to_that_architect_s_role_not_the_root_s(tmp_path, hub, api):
    """INFRA-7983's tester, 2026-12-05: a Legion child has an architect of its own, which Dispatch records among the
    child's role holders, and no claim. The re-drive sent the child's row to the root's architect by the root's
    claim, which then had to relay it (dispatch://INFRA-7983/comment/8b835d93-2b52-42e0-9aa2-306c7a2852ef). The row
    goes to the child's own architect, by its role since its pod is released, whoever opened the ask, and to nobody
    else."""
    sent = Sent()
    hub.answers[CHILD_ROLE] = (200, {"recipient": CHILD_ARCH})
    hub.answers[ROLE] = (200, {"holder": ARCH, "holder_state": "live"})
    lines = run(api(), driver(tmp_path, sent), streams=COACH_AND_CONTROLLER)

    assert sent == [] and found(lines, "NO-EXECUTOR") == []
    assert [(g["path"], g["topic"], g["source"]) for g in hub.got] == [
        ("/v1/messages/publish", f"notifications.role.{CHILD_ROLE}", "agent")]
    [row] = redrive.Ledger.load(tmp_path / "redrive.json").rows.values()
    assert (row["executor"], row["role"], row["attempts"][-1]["delivered"]) == (CHILD_ROLE, True, True)


def test_a_grandchild_with_no_architect_goes_to_the_nearest_architect_above_it_not_the_root_s(tmp_path, hub):
    """The walk up the tree stops at the first issue that has an architect. BET-11 has none of its own, so its row goes
    to BET-10's architect, which Dispatch records among BET-10's role holders, and not to the architect that claims the
    root BET-9. The role still takes its deployment from the root's claim, since a child carries no claim."""
    sent = Sent()
    hub.answers[CHILD_ROLE] = (200, {"recipient": CHILD_ARCH})
    hub.answers[ROLE] = (200, {"holder": ARCH, "holder_state": "live"})
    api = answered("BET-11", author=session(DEAD, "Legion implementer · BET-11"), parent="BET-10", live=(LEAD, CTRL))
    api.issues["BET-10"] = issue("BET-10", status="backlog", parent="BET-9")
    api.issues["BET-10"]["role_holders"] = [{"role": "architect", "session": CHILD_ARCH}]
    api.issues["BET-9"] = issue("BET-9", labels=["legion"], claim=architect(ARCH, "BET-9"))
    lines = run(api, driver(tmp_path, sent), streams=COACH_AND_CONTROLLER)

    assert sent == [] and found(lines, "NO-EXECUTOR") == []
    assert [g["topic"] for g in hub.got] == [f"notifications.role.{CHILD_ROLE}"]
    assert f"the Legion architect of BET-10 (role {CHILD_ROLE}), and BET-11 is in its tree" in hub.got[0]["message"]


@pytest.mark.parametrize(("answer", "outcome"), [
    pytest.param((200, {"holder": ARCH, "holder_state": "live"}), "delivered", id="live holder"),
    pytest.param((200, {"recipient": ARCH}), "delivered", id="handed to the stopped session's daemon"),
    pytest.param((202, {"kept": True, "kept_reason": "holder_lapsed", "holder": ARCH, "holder_state": "gone",
                        "kept_until": int((NOW + timedelta(minutes=50)).timestamp() * 1000)}), "kept", id="kept"),
    pytest.param(None, "refused", id="the hub's 404 keeps nothing"),
])
def test_a_role_message_delivered_kept_or_refused_is_recorded_and_reported_as_such(tmp_path, hub, answer, outcome):
    """The hub answers a role publish three ways. A kept message is not delivered yet, and a 404 is a refusal: the
    hub kept nothing, so no line may say it was sent, on the run that sent it or on a later run inside its time."""
    if answer is not None:
        hub.answers[ROLE] = answer
    lines = run(legion_tree(), driver(tmp_path))

    attempt = redrive.Ledger.load(tmp_path / "redrive.json").rows["BET-10|ask|q1"]["attempts"][-1]
    assert (attempt["delivered"], attempt.get("kept", False)) == (outcome == "delivered", outcome == "kept")
    assert ("NOT DELIVERED" in drive_of(lines)[0]) == (outcome == "refused")

    again = drive_of(run(legion_tree(), driver(tmp_path), now=NOW + timedelta(minutes=10)))[0]
    assert len(hub.got) == 1, "inside its time the row is not driven again"
    assert ("was sent" in again, "kept" in again, "NOT DELIVERED" in again) == (
        outcome == "delivered", outcome == "kept", outcome == "refused")


@pytest.mark.parametrize(("markers", "caller"), [
    pytest.param({"DISPATCH_SESSION_ID": LIVE}, LIVE, id="an OMP session in a Legion pod has only the Dispatch marker"),
    pytest.param({"OMP_SESSION_ID": ASKER, "CLAUDE_CODE_SESSION_ID": LEAD, "DISPATCH_SESSION_ID": LIVE}, ASKER,
                 id="the harness's own marker first"),
    pytest.param({"CLAUDE_CODE_SESSION_ID": ASKER, "DISPATCH_SESSION_ID": LIVE}, ASKER,
                 id="Claude Code's own id over a Dispatch marker its parent left"),
    pytest.param({"DISPATCH_SESSION_ID": ""}, None, id="an empty marker names no session"),
    pytest.param({}, None, id="a timer names no session"),
])
def test_the_caller_session_is_the_first_session_marker_that_is_set(monkeypatch, markers, caller):
    for name, value in markers.items():
        monkeypatch.setenv(name, value)
    assert sources.caller_session() == caller


def test_a_role_publish_is_an_agent_s_names_the_session_that_runs_it_and_raises_on_the_hub_s_refusal(hub, monkeypatch):
    """The hub keeps a role message for the role's next holder only for a sender session, which hears if the copy
    expires, so the publish names the session the re-drive runs in: here the Dispatch marker, all an OMP session in
    a Legion pod has. It is never a person's or a daemon's."""
    hub.answers[ROLE] = (202, {"kept": True, "kept_reason": "unclaimed", "kept_until": 1})
    monkeypatch.setenv("DISPATCH_SESSION_ID", ASKER)
    sources.envoy_role_publish(ROLE, "a reminder", idempotency_key="k1")
    monkeypatch.delenv("DISPATCH_SESSION_ID")
    with pytest.raises(sources.SourceError, match="HTTP 404"):
        sources.envoy_role_publish("legion-bet-bet-8-architect", "a reminder", idempotency_key="k2")

    first, second = hub.got
    assert (first["path"], first["topic"], first["source"], first["source_session"], first["handoff"]) == (
        "/v1/messages/publish", f"notifications.role.{ROLE}", "agent", ASKER, True)
    assert second["source"] == "agent" and "source_session" not in second


def comment_reply_to(actor: dict, live=(CTRL,), parent=None) -> FakeDispatch:
    """BET-1, under PARENT when one is given, with Sami's reply under ACTOR's comment, and nothing else that could
    take it."""
    events = [ev("comment.created", actor, 3, id="c1", body="What I found"),
              ev("comment.created", SAMI, 2, id="c2", reply_to="c1", thread_root_id="c1", body="What did we learn?")]
    return FakeDispatch([issue("BET-1", status="backlog", events=events, parent=parent)], live=live)


def under_stream(key: str, live=(CTRL,), labels=()) -> FakeDispatch:
    api = answered(parent=key, labels=labels, live=live)
    api.issues[key] = issue(key, status="backlog", labels=["stream"])
    return api


CONTROLLER = session(CTRL, "Legion controller · BET")


@pytest.mark.parametrize(("api", "streams"), [
    pytest.param(lambda: comment_reply_to(CONTROLLER), {}, id="the comment he replied to"),
    pytest.param(lambda: answered(author=CONTROLLER, live=(CTRL,)), {}, id="the ask"),
    pytest.param(lambda: answered(claim=CONTROLLER, live=(CTRL,)), {}, id="the claim"),
    pytest.param(lambda: under_stream("OSSV-5"),
                 {"OSSV-5": {"project": "OSSV", "lead": {"title": "Legion controller · OSSV", "session": CTRL}}},
                 id="the scoreboard of the issue's stream"),
    pytest.param(lambda: answered(live=(CTRL,)),
                 {"BET-83": {"project": "BET", "lead": {"title": "Legion controller · BET", "session": CTRL}}},
                 id="the project's one scoreboard"),
    pytest.param(lambda: answered(author=session(CTRL, "ORCH: renamed"), live=(CTRL,)),
                 {"OSSV-1": {"project": "OSSV", "lead": {"title": "Legion controller · OSSV", "session": CTRL}}},
                 id="an asker another project's scoreboard names a controller"),
])
def test_a_live_legion_controller_is_never_an_executor_whichever_way_it_comes_in(tmp_path, api, streams):
    """A controller drops every message another agent sends it, while the hub reports the message delivered. So a
    controller, live and the only candidate, is passed over, and the row is a NO-EXECUTOR row that names it."""
    sent = Sent()
    lines = run(api(), driver(tmp_path, sent), streams=streams)

    assert sent == []
    why = found(lines, "NO-EXECUTOR")
    assert len(why) == 1 and CTRL in why[0] and "Legion controller" in why[0]


def test_one_reading_is_enough_to_name_a_legion_controller():
    """The agent registry, a stream's scoreboard and the title an actor carried on Dispatch each name a controller
    alone, whatever title another reading gives the same session."""
    by_registry, by_board, by_claim, by_comment = (f"01a1c{i}00-0000-0000-0000-000000000000" for i in range(4))
    data = {"live": {by_registry: "Legion controller · BET", LIVE: "PIPE: task pipeline"},
            "streams": {"BET-83": {"lead": {"session": by_board, "title": "Legion controller · BET"}},
                        "BET-59": {"lead": None}},
            "meta": {"BET-1": {"claim": {"actor": session(by_claim, "Legion controller · BET")}},
                     "BET-2": {"claim": None}}}
    w = redrive.Wait("BET-1", "comment", "c1", "row", "1h", author=session(by_registry, "ORCH: renamed"),
                     replied_to=session(by_comment, "Legion controller · OSSV"))
    assert redrive.legion_controllers([w], data) == {by_registry, by_board, by_claim, by_comment}


@pytest.mark.parametrize(("recorded_name", "streams"), [
    pytest.param("Legion controller · BET", {}, id="the ledger names the controller"),
    pytest.param("ORCH: a title from before", COACH_AND_CONTROLLER, id="this run's scoreboard names it"),
])
def test_a_drive_recorded_to_a_controller_is_not_waited_out(tmp_path, hub, recorded_name, streams):
    """A ledger from before this rule holds drives to a controller that the hub reported delivered and the controller
    dropped. Such a drive is not waited out: the row goes to its architect now, as drive 2. The drive to the architect
    is then waited out like any other."""
    led = redrive.Ledger(tmp_path / "redrive.json")
    sent_at, due = "2026-10-25T11:40:00Z", "2026-10-25T12:40:00Z"
    led.rows["BET-10|ask|q1"] = {
        "issue": "BET-10", "kind": "ask", "node": "q1", "first_seen": sent_at, "id": "r1", "cleared_at": None,
        "waited": "2d 11h", "due": due, "executor": CTRL, "executor_name": recorded_name,
        "attempts": [{"at": sent_at, "executor": CTRL, "name": recorded_name, "due": due, "delivered": True}]}
    led.save()
    hub.answers[ROLE] = (200, {"holder": ARCH, "holder_state": "live"})
    lines = run(legion_tree(), driver(tmp_path), streams=streams)

    assert [g["idempotency_key"] for g in hub.got] == ["redrive:BET-10|ask|q1:2"]
    assert found(lines, "PAST-ACK") == []
    line = drive_of(lines)[0]
    assert line.startswith(f" 2: Legion architect · BET-9 (role {ROLE}); ")
    assert f"drive 1 went to {recorded_name} ({CTRL})" in line, "the drive line names the controller drive 1 went to"
    assert redrive.Ledger.load(tmp_path / "redrive.json").rows["BET-10|ask|q1"]["executor"] == ROLE
    run(legion_tree(), driver(tmp_path), streams=streams, now=NOW + timedelta(minutes=10))
    assert len(hub.got) == 1, "a drive to the architect inside its time is not sent again"


def test_legion_work_no_architect_claims_is_no_executor_and_goes_to_no_coach_or_controller(tmp_path, hub):
    sent = Sent()
    api = answered(labels=["legion"], live=(LIVE, LEAD, CTRL))
    lines = run(api, driver(tmp_path, sent), streams=COACH_AND_CONTROLLER)
    assert sent == [] and hub.got == []
    assert len(found(lines, "NO-EXECUTOR")) == 1


def test_legion_work_no_architect_claims_goes_to_no_lead_of_the_stream_above_it(tmp_path, hub):
    """BET-1 hangs off the stream issue BET-59, whose lead is live. Legion work goes to no stream's lead, so with no
    architect it is NO-EXECUTOR; the same row outside Legion goes to that lead, by the stream rule."""
    streams = {"BET-59": {"project": "BET", "lead": {"title": "FRAC", "session": LEAD}}}
    sent = Sent()
    legion = run(under_stream("BET-59", live=(LEAD,), labels=["legion"]), driver(tmp_path, sent), streams=streams)
    assert sent == [] and hub.got == [] and len(found(legion, "NO-EXECUTOR")) == 1

    run(under_stream("BET-59", live=(LEAD,)), driver(tmp_path / "b", sent), streams=streams)
    assert [s["to"] for s in sent] == [LEAD]
    assert "you lead stream BET-59, which BET-1 belongs to" in sent[0]["message"]


def test_an_architect_claim_that_names_no_deployment_gets_no_guessed_role(tmp_path, hub):
    """The role names the architect's deployment, which the issue's project does not tell. With no machine on the
    claim's session, no role is guessed: the architect's session takes the row only while it is alive."""
    sent = Sent()
    released = run(legion_tree(machine=None), driver(tmp_path, sent), streams=COACH_AND_CONTROLLER)
    assert sent == [] and hub.got == []
    why = found(released, "NO-EXECUTOR")
    assert len(why) == 1 and ARCH in why[0]

    run(legion_tree(machine=None, live=(ARCH,)), driver(tmp_path / "b", sent))
    assert [s["to"] for s in sent] == [ARCH] and hub.got == []


def test_a_live_session_that_opened_a_legion_row_s_ask_still_takes_it(tmp_path, hub):
    sent = Sent()
    run(legion_tree(author=session(LIVE, "Legion implementer · BET-10"), live=(LIVE,)), driver(tmp_path, sent))
    assert [s["to"] for s in sent] == [LIVE] and hub.got == []


def test_a_dry_run_names_the_architect_s_role_and_publishes_and_records_nothing(tmp_path, hub):
    lines = run(legion_tree(), driver(tmp_path, dry_run=True))
    assert hub.got == [] and not (tmp_path / "redrive.json").exists()
    assert "would send" in drive_of(lines)[0] and ROLE in drive_of(lines)[0]


def test_a_paused_session_keeps_its_row_and_the_registry_alone_never_decides(tmp_path):
    """2026-10-29: a paused lane was restarted because a check could not tell 'paused' from 'wedged'. A session the
    agent registry does not list is looked up in this box's panes and its pane is read for the pause screen."""
    sent = Sent()
    api = answered(author=session(DEAD, "PAUSED: a lane"))  # DEAD is simply absent from /api/v1/agents
    d = driver(tmp_path, sent, panes={DEAD: "%20"}, screen="\n  P A U S E D  \n  press enter to resume\n")
    lines = run(api, d)

    assert [s["to"] for s in sent] == [DEAD], "a paused session is alive and keeps the row"
    assert drive_of(lines) == [f" 1: PAUSED: a lane ({DEAD}), paused: the message waits for it; sent; "
                               "acknowledge by 2026-10-25T13:00:00Z"]


def test_a_session_with_no_pane_is_passed_over_and_is_never_called_dead(tmp_path):
    sent = Sent()
    api = answered(author=session(DEAD, "LANE: an unlisted lane"), parent="BET-59", live=(LIVE, LEAD))
    api.issues["BET-59"] = issue("BET-59", status="backlog", labels=["stream"])
    streams = {"BET-59": {"project": "BET", "lead": {"title": "FRAC", "session": LEAD}}}
    lines = run(api, driver(tmp_path, sent, panes={}), streams=streams)

    assert [s["to"] for s in sent] == [LEAD]
    assert "LANE" not in " ".join(drive_of(lines))  # it was passed over for the lead, not reported
    api2 = answered(author=session(DEAD, "LANE: an unlisted lane"))
    alone = run(api2, driver(tmp_path / "b", Sent(), panes={}))
    why = found(alone, "NO-EXECUTOR")[0]
    assert f"LANE: an unlisted lane ({DEAD}) is not listening on Envoy and has no pane on this box" in why
    # It says what was checked, never that the session is gone for good, and never that it should be restarted.
    assert not re.search(r"\b(dead|gone|wedged|restart\w*)\b", why, re.I)


def test_a_session_taken_off_the_lead_roster_is_not_a_lead(tmp_path):
    """The four sessions removed from the roster on 2026-10-29 are not leads, whatever a scoreboard still says."""
    sent = Sent()
    api = answered(author=None, parent="BET-59")
    api.issues["BET-59"] = issue("BET-59", status="backlog", labels=["stream"])
    streams = {"BET-59": {"project": "BET", "lead": {"title": "OMP PO", "session": OFF_ROSTER}}}
    lines = run(api, driver(tmp_path, sent, panes={OFF_ROSTER: "%4"}), streams=streams)

    assert sent == []
    assert found(lines, "NO-EXECUTOR"), "it is reported, not quietly handed to a session off the roster"
    assert OFF_ROSTER not in " ".join(lines)
    assert "stream BET-59 (its scoreboard names no lead)" in lines[0]


def test_a_dry_run_names_the_executor_and_sends_and_records_nothing(tmp_path):
    sent = Sent()
    api = answered(author=session(LIVE, "PIPE"))
    lines = run(api, driver(tmp_path, sent, dry_run=True))

    assert sent == [], "a dry run sends nothing"
    assert not (tmp_path / "redrive.json").exists(), "a dry run records nothing"
    assert drive_of(lines) == [f" 1: PIPE ({LIVE}); would send; acknowledge by 2026-10-25T13:00:00Z"]


def test_a_row_that_stopped_waiting_closes_its_record(tmp_path):
    """A session reply in the thread takes the row off the list; the record closes, so a later recurrence is drive 1
    again rather than an endless escalation."""
    sent = Sent()
    api = answered(author=session(LIVE, "PIPE"))
    run(api, driver(tmp_path, sent))
    api.issues["BET-1"]["events"].append(ev("comment.created", session(LIVE), 1, id="c9", body="On it."))
    api.issues["BET-1"]["last_seq"] = len(api.issues["BET-1"]["events"])
    lines = run(api, driver(tmp_path, sent))

    assert found(lines, "WAITING-ON-US") == [] and len(sent) == 1
    assert redrive.Ledger.load(tmp_path / "redrive.json").rows["BET-1|ask|q1"]["cleared_at"] == "2026-10-25T12:00:00Z"


def test_a_hub_failure_is_reported_on_the_row_and_the_run_goes_on(tmp_path):
    def refuse(sid, message, idempotency_key, source="human"):
        raise OSError("hub down")

    api = answered(author=session(LIVE, "PIPE"))
    lines = run(api, driver(tmp_path, refuse))
    assert drive_of(lines) == [f" 1: PIPE ({LIVE}); NOT DELIVERED (hub down); acknowledge by "
                               "2026-10-25T13:00:00Z"]


def test_a_leads_own_run_drives_only_its_own_rows(tmp_path):
    sent = Sent()
    api = answered(author=session(LIVE, "PIPE"))
    lines = run(api, driver(tmp_path, sent), owner=LEAD)
    assert sent == [] and found(lines, "WAITING-ON-US") == []


def test_an_open_ask_waiting_on_an_agent_is_driven_too(tmp_path):
    sent = Sent()
    ask = {"id": "q5", "waiting_on": "agent", "age_seconds": 7200, "question": "Which gate?",
           "ref": "/issues/BET-1/asks/q5", "owner": {"issue": {"key": "BET-1"}}}
    api = FakeDispatch([issue("BET-1", status="backlog")], asks=[ask],
                       nodes={"q5": {"ask": {"id": "q5", "author": session(LIVE, "PIPE")}, "replies": []}})
    lines = run(api, driver(tmp_path, sent))
    assert [s["to"] for s in sent] == [LIVE]
    assert "This has waited 2h 0m for an agent" in sent[0]["message"]
    assert drive_of(lines) == [f" 1: PIPE ({LIVE}); sent; acknowledge by 2026-10-25T13:00:00Z"]


@pytest.mark.parametrize(("screen", "state"), [("the agent is working", "running"), ("  P A U S E D  ", "paused")])
def test_liveness_reads_the_pane_before_it_passes_a_session_over(screen, state):
    seen = []
    live = redrive.Liveness({}, locate=lambda sid: "%7", tmux=lambda *a, **k: seen.append(a) or screen)
    assert live.state(DEAD) == state
    assert ("capture-pane", "-p", "-t", "%7") in seen, "the pane is read, not only the registry"
    assert redrive.Liveness({DEAD: "t"}, locate=lambda sid: None).state(DEAD) == "running"
    assert redrive.Liveness({}, locate=lambda sid: None).state(DEAD) == "elsewhere"


def test_panes_asks_tmux_nothing_when_nothing_is_wanted():
    """Reading one pane's session id walks its process tree. An empty lookup must cost no walk: the first version of
    this walked every process on the box and did not return."""
    calls = []
    assert redrive.panes(set(), tmux=lambda *a, **k: calls.append(a) or "%1\t1\n") == {}
    assert calls == []


def test_the_ledger_survives_a_broken_file(tmp_path):
    bad = tmp_path / "redrive.json"
    bad.write_text("{not json")
    led = redrive.Ledger.load(bad)
    assert led.rows == {}
    led.rows["BET-1|ask|q1"] = {"issue": "BET-1", "attempts": []}
    led.save()
    assert redrive.Ledger.load(bad).rows["BET-1|ask|q1"]["issue"] == "BET-1"


def test_utc_times_are_written_without_microseconds():
    assert redrive.iso(datetime(2026, 10, 29, 17, 10, 5, 123456, tzinfo=UTC)) == "2026-10-29T17:10:05Z"


def test_the_omp_search_reads_past_a_process_named_in_bytes_that_are_not_utf8(monkeypatch):
    """A pane's process may name itself any bytes (prctl PR_SET_NAME); the search under it reads that name and goes on.
    The pane's children are given, since pgrep over a busy host can pass its own 5 s limit."""
    with process_named() as named:
        monkeypatch.setattr(redrive, "_children", lambda pid: [named.pid] if pid == 4242 else [])
        assert redrive._omp_pid(4242) is None
