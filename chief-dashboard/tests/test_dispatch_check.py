"""dispatch-check on Dispatch responses: BET-3's recorded issue and events (tests/data/dispatch_check/bet-3.json, read
from Dispatch 2026-10-25, document diffs trimmed) and small issues built in the same shape for each other check.

The fake answers the /api/v2 routes in production's v2 shapes (tests/data/dispatch_v2): each list as {items, total,
limit, offset}, paged by limit and offset; an issue's artifacts with their newest version number and no versions; an
ask item's replies under `thread`, with include=thread only. It refuses a call scripts/tests/dispatch_v2/routes.json
does not serve. bet-3.json was read from the earlier API version: its events are equal on v2, and its ask is served as
the v2 item (`v2_ask`) and its references' edges as the rows of the references list."""

from __future__ import annotations

import copy
import json
import sys
import urllib.parse
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from chief_dashboard import dispatch_check as dc
from chief_dashboard.sources import Dispatch, SourceError

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "tests"))
import dispatch_v2_routes  # noqa: E402 - found through the path above

NOW = datetime(2026, 10, 25, 12, 0, tzinfo=UTC)
LIVE = "01a1live-0000-0000-0000-000000000000"
DEAD = "01a1dead-0000-0000-0000-000000000000"
SAMI = {"kind": "user", "id": "sami@theorem.dev"}
RECORDED = json.loads((Path(__file__).parent / "data" / "dispatch_check" / "bet-3.json").read_text())
V2_DATA = Path(__file__).parent / "data" / "dispatch_v2"


def iso(t: datetime) -> str:
    return t.isoformat().replace("+00:00", "Z")


def ago(hours: float) -> str:
    return iso(NOW - timedelta(hours=hours))


def session(sid: str = LIVE, title: str = "LEAD: the lead") -> dict:
    return {"kind": "session", "id": sid, "origin": {"session_title": title}}


def ev(type_: str, who: dict, hours: float, **payload) -> dict:
    return {"type": type_, "actor": who, "created_at": ago(hours), "payload": payload}


def issue(key: str, status: str = "in_progress", claim: dict | None = None, events=(), artifacts=(), links=(),
          parent: str | None = None, labels=(), assignee: str = "sami@theorem.dev") -> dict:
    return {"key": key, "title": f"title of {key}", "status": status, "last_seq": len(events),
            "claim": {"actor": claim, "at": ago(48)} if claim else None, "events": list(events),
            "artifacts": list(artifacts), "external_links": list(links), "parent": parent, "labels": list(labels),
            "assignee": assignee}


def open_ask(aid: str, key: str, hours: float, question: str, waiting_on: str = "agent") -> dict:
    """An open ask as GET /api/v2/asks lists it (tests/data/dispatch_v2/asks-infra.json), opened HOURS before NOW."""
    return {"id": aid, "issue_key": key, "question": question, "state": "open", "created_at": ago(hours),
            "waiting_on": waiting_on, "ref": f"dispatch://{key}/ask/{aid}", "issue": {"key": key}}


def v2_ask(recorded: dict) -> dict:
    """An ask as the earlier API answered it ({ask, replies, ...}), as the v2 ask item: the ask's members at the top
    level and its replies under `thread`."""
    return {**recorded["ask"], "thread": {"replies": recorded["replies"]}}


def page(rows: list, q: dict, **extra) -> dict:
    """One page of a v2 list, paged by limit and offset as production pages it."""
    limit, offset = int(q.get("limit", 50)), int(q.get("offset", 0))
    return {**extra, "items": rows[offset:offset + limit], "total": len(rows), "limit": limit, "offset": offset}


def artifact_row(a: dict) -> dict:
    """An artifact as the v2 issue item lists it: its newest version's number, and no versions."""
    numbers = [v["number"] for v in a.get("versions") or [{"number": 1}]]
    return {**{k: v for k, v in a.items() if k != "versions"}, "latest_version": max(numbers),
            "version_count": len(numbers)}


class FakeDispatch(Dispatch):
    """Serves the /api/v2 routes dispatch_check reads from in-memory issues; records every path it was asked for."""

    def __init__(self, issues: list[dict], asks=(), live=(LIVE,), texts=None, streams=(), fail=(), nodes=None,
                 refs=None, boards=None, files=(), as_of: str | None = None) -> None:
        self.server = "https://dispatch.test"
        self.issues = {i["key"]: i for i in issues}
        self.asks = list(asks)
        self.live = list(live)
        self.texts = texts or {}
        self.streams = list(streams)
        self.fail = set(fail)
        self.nodes = nodes or {}  # comment, ask and message items by id, in their v2 shape
        self.refs = refs or {}  # dispatch:// ref: the rows of its references list
        self.boards = boards or {}  # stream issue key: its latest scoreboard.json, version 3
        self.files = set(files)  # artifact ids that are files: their item has no markdown
        self.as_of = as_of or iso(NOW)  # the open-ask list's `as_of`
        self.paths: list[str] = []

    def get(self, path: str):
        self.paths.append(path)
        dispatch_v2_routes.check("GET", path)
        url = urllib.parse.urlparse(path)
        q = dict(urllib.parse.parse_qsl(url.query))
        parts = url.path.removeprefix("/api/v2/").split("/")
        if parts[0] in self.fail or q.get("project") in self.fail:
            raise SourceError(f"GET {path}: HTTP 500")
        if parts == ["projects"]:
            return page([{"key": k, "name": k} for k in ("BET", "INFRA", "OSSV")], q)
        if parts == ["agents"]:
            return page([{"session_id": s, "title": f"live {s[:8]}"} for s in self.live], q)
        if parts == ["asks"]:
            return page([a for a in self.asks if (a.get("issue_key") or "").startswith(q["project"] + "-")], q,
                        as_of=self.as_of)
        if parts[0] == "artifacts":
            if len(parts) == 4:  # a scoreboard.json version: the file itself
                if parts[3] != "3":
                    raise SourceError(f"GET {path}: HTTP 404")
                return self.boards[parts[1].removeprefix("sb-")]
            if parts[1] in self.files:
                return {"id": parts[1], "kind": "file"}
            text = {"markdown": self.texts.get(parts[1], "")} if q.get("include") == "text" else {}
            return {"id": parts[1], "kind": "doc", **text}
        if parts == ["references"]:
            return page(self.refs.get(q["to"], []), q, node={"ref": q["to"]})
        if parts[0] in ("comments", "asks", "messages"):
            node = copy.deepcopy(self.nodes.get(parts[1], {"id": parts[1], "replies": []}))
            if parts[0] == "asks":
                thread = node.pop("thread", {"replies": []})
                node.pop("replies", None)
                if q.get("include") == "thread":
                    node["thread"] = thread
            return node
        if parts == ["issues"]:
            if q.get("label") == "stream":
                return page(self.streams, q)
            return page([{k: v for k, v in i.items() if k not in ("events", "artifacts")} for i in self.issues.values()
                         if i["key"].startswith(q["project"] + "-")], q)
        if parts[1] not in self.issues:
            raise SourceError(f"GET {path}: HTTP 404")
        i = self.issues[parts[1]]
        if len(parts) == 3:  # the events after `after`; the page's `total` counts those
            return page([e for n, e in enumerate(i["events"], 1) if n > int(q["after"])], {"limit": q["limit"]})
        out = {k: v for k, v in i.items() if k != "events"}
        out["artifacts"] = [artifact_row(a) for a in out["artifacts"]]
        if i["key"] in self.boards:
            out["artifacts"].append({"id": f"sb-{i['key']}", "slug": "scoreboard-json", "name": "scoreboard.json",
                                     "kind": "file", "latest_version": 3, "version_count": 3})
        return out


def no_prs(keys, linked):
    return {}


def check(api: FakeDispatch, scope: dc.Scope, github=no_prs, now: datetime = NOW, owner: str | None = None,
          streams: dict | None = None) -> list[str]:
    return dc.run(api, scope, github, [p["key"] for p in api.projects()], streams or {}, now, owner)


def found(lines: list[str], kind: str) -> list[str]:
    """The findings of KIND, without their owner."""
    return [ln.removeprefix(f"DISPATCH-{kind} ").split(" | owner: ")[0] for ln in lines
            if ln.startswith(f"DISPATCH-{kind} ")]


def owners(lines: list[str]) -> list[str]:
    return [ln.split(" | owner: ")[1] for ln in lines if " | owner: " in ln]


def test_unowned_no_claim_dead_claim_and_extra_issue():
    api = FakeDispatch([
        issue("BET-1"),
        issue("BET-2", claim=session(DEAD, "OLD: gone")),
        issue("BET-3", claim=session()),
        issue("BET-4", status="backlog"),
        issue("INFRA-9", status="backlog"),
    ])
    lines = found(check(api, dc.Scope("BET", issues=["INFRA-9"])), "UNOWNED")
    assert lines == [
        "BET-1 [in_progress] title of BET-1 (no claim)",
        f"BET-2 [in_progress] title of BET-2 (claim by OLD: gone since {ago(48)[:16]}Z: not running)",
        "INFRA-9 [backlog] title of INFRA-9 (no claim)",
    ]


def test_an_issue_assigned_to_another_person_is_theirs_not_unowned():
    # FRAC, 10-25: BET-62 is Jason's (assignee jason@theorem.dev, his own agent wrote it, its spec waits on his ask);
    # his agent holds no claim, so every BET lead got it as unowned each hour.
    api = FakeDispatch([issue("BET-62", assignee="jason@theorem.dev"), issue("BET-63")])
    assert found(check(api, dc.Scope("BET")), "UNOWNED") == ["BET-63 [in_progress] title of BET-63 (no claim)"]


def test_quiet_after_24_hours_without_activity():
    plan = [{"slug": "plan-md", "id": "p"}]
    api = FakeDispatch([
        issue("BET-1", claim=session(), artifacts=plan, events=[ev("comment.created", session(), 30, id="c")]),
        issue("BET-2", claim=session(), artifacts=plan, events=[ev("comment.created", session(), 2, id="c")]),
        issue("BET-3", claim=session(), artifacts=plan, events=[
            ev("issue.created", session(), 50, status="triage"),
            ev("issue.updated", session(), 3, status="in_progress"),  # a status change counts
        ]),
    ], texts={"p": "due 2026-10-30"})
    assert found(check(api, dc.Scope("BET")), "QUIET") == [
        "BET-1 [in_progress] title of BET-1 (claimed by live 01a1live; last comment.created 1d 6h ago)"]


def test_needs_review_waiting_on_an_open_linked_pr_is_not_quiet():
    """A needs_review issue whose linked pull request is still open waits on a reviewer or an upstream maintainer,
    so an hourly QUIET row there only makes its lane answer every hour to say the same thing. BET-123 was flagged
    six times in six hours while rocq-prover/rocq#22607 sat rebased and green."""
    plan = [{"slug": "plan-md", "id": "p"}]
    url = "https://github.com/o/r/pull/22607"
    api = FakeDispatch([
        issue("BET-123", status="needs_review", claim=session(), artifacts=plan, links=[url],
              events=[ev("comment.created", session(), 30, id="c")]),
        issue("BET-124", status="needs_review", claim=session(), artifacts=plan, links=[url],
              events=[ev("comment.created", session(), 30, id="c")]),
    ], texts={"p": "due 2026-10-30"})

    open_pr = {"BET-123": {url: pr(url)}, "BET-124": {url: pr(url, state="MERGED", merged=True)}}
    rows = found(check(api, dc.Scope("BET"), github=lambda keys, linked: open_pr), "QUIET")
    # BET-123 waits on the open pull request. BET-124's is merged, so its silence is its own and it stays quiet.
    assert rows == [
        "BET-124 [needs_review] title of BET-124 (claimed by live 01a1live; last comment.created 1d 6h ago)"]


AUDIT = """# Audit

| \\# | What you asked | Owner | Delivered by (UTC) |
|---|---|---|---|
| 1 | Ship BET-1 | LEAD | 10-24 |
| 2 | Ship BET-2 | LEAD | 10-24 18:00 |
| 3 | Ship the report | LEAD | done 10-20 |
| 4 | Ship BET-1 later | LEAD | 10-30 |
| 5 | Ship with no date | LEAD | when ready |
| 6 | Ship the slides | LEAD | 2026-10-23 |
"""


def test_overdue_rows_of_the_audit_table():
    api = FakeDispatch([
        issue("BET-1", claim=session()),
        issue("BET-2", status="done"),
        issue("BET-142", status="in_progress", claim=session(), artifacts=[{"slug": "audit-md", "id": "a"}]),
    ], texts={"a": AUDIT})
    lines = check(api, dc.Scope("BET", audit=("BET-142", "audit-md")))
    assert found(lines, "OVERDUE") == [
        '#1 Ship BET-1 (owner LEAD; due 10-24 23:59Z, 12h 1m ago; "10-24"; BET-1 in_progress)',
        "#6 Ship the slides (owner LEAD; due 10-23 23:59Z, 1d 12h ago; \"2026-10-23\"; "
        "no issue key: mark the cell 'done' when delivered)",
    ]
    assert lines[-1].endswith("audit dispatch://BET-142/artifact/audit-md: 6 rows, 1 with no date (#5); re-drive off")


def at(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def test_waiting_on_us_keeps_the_recorded_bet3_answer_until_a_session_cites_the_ask():
    """Recorded: CHIEF opened ask cd767725 on BET-3, Sami answered it 10-24 19:48Z; PIPE then opened another ask and
    commented on BET-3 (00:31Z, 00:33Z), which does not follow this answer; PIPE's spec version of 02:51:55Z cites it."""
    rec = dict(RECORDED["issue"], events=RECORDED["events"], last_seq=len(RECORDED["events"]))
    ask_id = "cd767725-a0e3-4c07-b672-d56e99337e24"
    refs = {r: v["edges"] for r, v in RECORDED["references"].items()}
    parent = issue(rec["parent"], status="done")  # BET-3's parent, read for its stream
    api = FakeDispatch([rec, parent], live=(), refs=refs, nodes={ask_id: v2_ask(RECORDED["ask"])})
    for t in ("2026-10-25T00:30:00Z", "2026-10-25T00:34:00Z", "2026-10-25T02:46:00Z"):
        lines = found(check(api, dc.Scope("BET"), now=at(t)), "WAITING-ON-US")
        assert len(lines) == 1, t
        assert lines[0].startswith('BET-3 answer "The author merges after review Delete that rule immediately" to: ')
        assert lines[0].endswith("no event from the session that asked, no reply in the ask's thread and no session "
                                 "citation since)")
    assert found(check(api, dc.Scope("BET"), now=at("2026-10-25T02:52:00Z")), "WAITING-ON-US") == []
    assert f"/api/v2/asks/{ask_id}?include=thread" in api.paths


def answered(hours: float, opener: str = DEAD) -> dict:
    return ev("ask.answered", SAMI, hours, id="a1", author={"kind": "session", "id": opener}, question="Merge?",
              answer={"selected": ["Yes"], "text": None})


def test_waiting_on_us_an_answer_is_followed_only_by_its_asker_its_thread_or_a_citation():
    other = session(LIVE, "OTHER: busy")
    asker = session(DEAD, "ASKER: asked")
    cases = {
        "other session acts": ([answered(5), ev("comment.created", other, 4, id="x"),
                                ev("ask.opened", other, 3, id="a2")], {}, {}, True),
        "asker acts": ([answered(5), ev("artifact.version", asker, 4)], {}, {}, False),
        "thread reply": ([answered(5), ev("comment.created", other, 4, id="x", ask_id="a1")], {}, {}, False),
        "session reply read from the ask": ([answered(5)], {"a1": {"id": "a1", "thread": {"replies": [
            {"id": "r", "author": other, "created_at": ago(4)}]}}}, {}, False),
        "cited by a document": ([answered(5)], {}, {"dispatch://BET-1/ask/a1": [
            {"direction": "in", "node": {"kind": "artifact", "id": "d", "ref": "dispatch://INFRA-2/spec"},
             "created_at": ago(4)}]}, False),
        "cited only after now": ([answered(5)], {}, {"dispatch://BET-1/ask/a1": [
            {"direction": "in", "node": {"kind": "artifact", "id": "d"}, "created_at": ago(-1)}]}, True),
    }
    for name, (events, nodes, refs, flagged) in cases.items():
        api = FakeDispatch([issue("BET-1", status="backlog", events=events)], nodes=nodes, refs=refs)
        lines = found(check(api, dc.Scope("BET")), "WAITING-ON-US")
        assert bool(lines) == flagged, name

def test_waiting_on_us_an_answered_approval_needs_no_acknowledgement():
    """Sami, 2026-11-05 23:03Z: an acknowledgement of his approval is noise. An answered approval ask is acted on by the
    Legion daemon or the architect's next version, so it is never a row, whether he approved or requested changes; an
    answered question still is, even one worded like an approval."""
    def answered_ask(kind: str, selected: str) -> dict:
        return ev("ask.answered", SAMI, 5, id="a1", author={"kind": "session", "id": DEAD}, kind=kind,
                  question="Approve spec.md (version 10) and verification.md (version 9)?",
                  answer={"selected": [selected], "text": "trim it"})
    cases = {"approved": (answered_ask("approval", "Approve"), False),
             "changes requested": (answered_ask("approval", "Request changes"), False),
             "a question worded like an approval": (answered_ask("question", "Approve"), True)}
    for name, (event, flagged) in cases.items():
        api = FakeDispatch([issue("BET-1", status="backlog", events=[event])])
        assert bool(found(check(api, dc.Scope("BET")), "WAITING-ON-US")) == flagged, name



def test_waiting_on_us_a_comment_is_followed_by_a_session_citation_reply_or_resolution_anywhere():
    ref = "dispatch://INFRA-107/comment/c1"
    events = [ev("comment.created", SAMI, 50, id="c1", body="I already have an agent for my omp fork")]
    cite = lambda kind, nid: {ref: [{"direction": "in", "created_at": ago(40),  # noqa: E731
                                     "node": {"kind": kind, "id": nid, "ref": f"dispatch://INFRA-26/{kind}/{nid}"}}]}
    cases = {
        "nothing": ({}, {}, True),
        # INFRA-107 comment 79972b4e was acted on through INFRA-26 ask 69f0af1d.
        "cited by a session's ask": ({"q": {"id": "q", "author": session()}}, cite("ask", "q"), False),
        "cited by sami's own comment": ({"k": {"id": "k", "author": SAMI, "replies": []}}, cite("comment", "k"),
                                        True),
        "resolved": ({"c1": {"id": "c1", "resolved_at": ago(10), "replies": []}}, {}, False),
        "session reply": ({"c1": {"id": "c1", "replies": [{"author": session(), "created_at": ago(45)}]}}, {},
                          False),
    }
    for name, (nodes, refs, flagged) in cases.items():
        api = FakeDispatch([issue("INFRA-107", status="backlog", events=events)], nodes=nodes, refs=refs)
        lines = found(check(api, dc.Scope("INFRA")), "WAITING-ON-US")
        assert bool(lines) == flagged, name


def test_each_line_names_its_owner_and_owner_filters():
    lead = "01a1lead-0000-0000-0000-000000000000"
    api = FakeDispatch([
        issue("BET-1", status="triage", claim=session()),  # a running claim holder
        issue("BET-2", claim=session(DEAD, "OLD: gone"), parent="BET-5"),  # dead claim: the stream's lead
        issue("BET-5", status="backlog", parent="BET-59"),
        issue("BET-59", status="backlog", labels=["stream"]),
        issue("BET-3", parent="BET-83"),  # a stream with no lead named
        issue("BET-83", status="backlog", labels=["stream"]),
        issue("BET-4"),  # no stream
    ])
    streams = {"BET-59": {"project": "BET", "lead": {"title": "FRAC", "session": lead}},
               "BET-83": {"project": "BET", "lead": None}}
    lines = check(api, dc.Scope("BET"), streams=streams)
    by = {ln.split(" ")[1]: ln.split(" | owner: ")[1] for ln in lines if ln.startswith("DISPATCH-UNOWNED")}
    assert by == {"BET-2": f"stream BET-59 lead FRAC ({lead})",
                  "BET-3": "stream BET-83 (its scoreboard names no lead)", "BET-4": "no owner"}
    assert "DISPATCH-STATUS BET-1 [triage] title of BET-1: work is running (claimed by live 01a1live); should be " \
           f"in_progress | owner: live 01a1live ({LIVE})" in lines
    mine = check(api, dc.Scope("BET"), streams=streams, owner="01a1lead")
    # BET-2's dead claim makes it UNOWNED, QUIET (no activity) and NO-PLAN, all for the stream's lead.
    assert [ln.split(" ")[0] for ln in mine[:-1]] == ["DISPATCH-UNOWNED", "DISPATCH-QUIET", "DISPATCH-NO-PLAN"]
    assert set(owners(mine)) == {f"stream BET-59 lead FRAC ({lead})"}
    assert mine[-1].startswith("DISPATCH-SUMMARY BET: 7 open BET + 0 other issues read; 1 UNOWNED, 1 QUIET, "
                               "0 OVERDUE, 0 WAITING-ON-US, 0 PAST-ACK, 0 NO-EXECUTOR, 0 STATUS, 1 NO-PLAN")
    assert "(owner 01a1lead* only)" in mine[-1]


def test_waiting_on_us_open_asks_and_comments():
    ask = open_ask("q1", "BET-1", 2, "Which  gate?")
    theirs = open_ask("q2", "BET-1", 1 / 60, "Mine?", waiting_on="human")
    plan = [{"slug": "plan-md", "id": "p"}]
    api = FakeDispatch([issue("BET-1", claim=session(), artifacts=plan, events=[
        ev("comment.created", SAMI, 5, id="c1", body="Why  is this late?"),
        ev("comment.created", SAMI, 4, id="c2", body="Answered one"),
        ev("comment.created", session(), 3, id="c3", reply_to="c2", body="Because."),
        ev("comment.created", SAMI, 4, id="c4", body="Resolved one"),
        ev("comment.resolved", SAMI, 3, id="c4"),
        ev("comment.created", SAMI, 2, id="c5", ask_id="q9", body="On an ask"),
        ev("message.created", SAMI, 1, body="Status?"),
    ])], asks=[ask, theirs], texts={"p": "due 10-30"})
    assert found(check(api, dc.Scope("BET")), "WAITING-ON-US") == [
        "BET-1 ask waiting on an agent for 2h 0m: Which gate? (https://dispatch.test/issues/BET-1/asks/q1)",
        "BET-1 comment by sami 5h 0m ago, unanswered and unresolved: Why is this late? "
        "(https://dispatch.test/issues/BET-1/comments/c1)",
        "BET-1 message: Status? (sami, 1h 0m ago; no agent comment, message or ask since)",
    ]


def recorded_v2(name: str):
    return json.loads((V2_DATA / name).read_text())


@pytest.mark.parametrize("name", ["asks-infra.json", "asks-ossv.json"])
def test_open_asks_sort_as_v1_did(name):
    """GET /api/v2/asks orders by the ask's own priority; the earlier API ordered by its issue's resolved priority
    (unset last), then created_at, then id (plan decision 3). Each fixture holds a project's open asks in the v2 list's
    order, their issues, and the id order the earlier API gave the same asks in the same minute. INFRA's own
    priorities run from 0 to 3 and unset, so a sort that drops priority fails on it; OSSV's asks inherit theirs, so a
    sort by the ask's own priority fails on it."""
    recorded = recorded_v2(name)
    project = recorded["items"][0]["issue_key"].rsplit("-", 1)[0]
    held = {i["key"] for i in recorded["issues"]}
    issues = [{**issue(i["key"], status=i["status"], parent=i["parent"], assignee=i["assignee"]), "title": i["title"],
               "priority": i["priority"], "resolved_priority": i["resolved_priority"]} for i in recorded["issues"]]
    # The asks' issues' parents, which the fixture does not hold: read for the streams, not for the order.
    issues += [issue(p, status="done") for p in sorted({i["parent"] for i in recorded["issues"] if i["parent"]} - held)]
    api = FakeDispatch(issues, asks=recorded["items"], as_of=recorded["as_of"])
    data = dc.read(api, dc.Scope(project), no_prs, [project], {}, NOW)
    assert [a["id"] for a in recorded["items"]] != recorded["v1_order"]  # the list's own order is not it
    assert [a["id"] for a in data["asks"]] == recorded["v1_order"]


def test_the_asks_of_each_project_stay_together():
    """The earlier API listed each project's open asks on its own, and the run read its projects in turn: INFRA's asks
    in their order, then OSSV's (an extra issue of OSSV adds its project). OSSV holds asks of resolved priority 1,
    above INFRA's last ones (2, 3 and unset), so one sort over both projects puts an OSSV ask among INFRA's. The run
    reads only the OSSV issue it covers, so OSSV's other asks sort as unset; the run prints none of them."""
    infra, ossv = recorded_v2("asks-infra.json"), recorded_v2("asks-ossv.json")
    rows = infra["issues"] + ossv["issues"]
    held = {i["key"] for i in rows}
    issues = [{**issue(i["key"], status=i["status"], parent=i["parent"], assignee=i["assignee"]), "title": i["title"],
               "priority": i["priority"], "resolved_priority": i["resolved_priority"]} for i in rows]
    issues += [issue(p, status="done") for p in sorted({i["parent"] for i in rows if i["parent"]} - held)]
    api = FakeDispatch(issues, asks=infra["items"] + ossv["items"], as_of=infra["as_of"])
    data = dc.read(api, dc.Scope("INFRA", issues=[ossv["items"][0]["issue_key"]]), no_prs, ["INFRA", "OSSV"], {}, NOW)
    ids = [a["id"] for a in data["asks"]]
    assert ids[:len(infra["v1_order"])] == infra["v1_order"]
    assert sorted(ids[len(infra["v1_order"]):]) == sorted(ossv["v1_order"])
    assert ids != [a["id"] for a in dc.sort_asks(data["asks"], {i["key"]: i["resolved_priority"] for i in rows})]


def test_the_wait_is_as_of_minus_created_at():
    """The v2 open-ask row has no age_seconds: its page carries `as_of`, and the wait is as_of - created_at, which the
    earlier age_seconds equalled on every INFRA row checked (2026-11-30). Neither the run's time nor the clock moves
    it: here as_of is 3h 25m after the ask, the run's NOW 4h."""
    ask = open_ask("q1", "BET-1", 4, "Which gate?")
    api = FakeDispatch([issue("BET-1", status="backlog")], asks=[ask], as_of=iso(NOW - timedelta(minutes=35)))
    assert found(check(api, dc.Scope("BET")), "WAITING-ON-US") == [
        "BET-1 ask waiting on an agent for 3h 25m: Which gate? (https://dispatch.test/issues/BET-1/asks/q1)"]


def test_the_ask_link_is_its_web_path():
    """v2's `ref` is dispatch://KEY/ask/ID; the line links the ask's page on the web app, {server}/issues/KEY/asks/ID,
    the path the earlier `ref` held (the first open ask of asks-infra.json, as if it waited on an agent)."""
    recorded = recorded_v2("asks-infra.json")
    row = {**recorded["items"][0], "waiting_on": "agent"}
    key = row["issue_key"]
    assert row["ref"] == f"dispatch://{key}/ask/{row['id']}"
    api = FakeDispatch([issue(key, status="backlog")], asks=[row], as_of=recorded["as_of"])
    (line,) = found(check(api, dc.Scope(key.rsplit("-", 1)[0])), "WAITING-ON-US")
    assert line.startswith(f"{key} ask waiting on an agent for ")
    assert line.endswith(f"(https://dispatch.test/issues/{key}/asks/{row['id']})") and "dispatch://" not in line


def test_follow_ups_read_v2_comment_ask_and_message_items():
    """The v2 items carry their members at the top level: an ask's author, and its replies only with include=thread,
    under `thread.replies` (ask-thread.json); a comment's author, resolved_at and replies (comment.json); a message's
    author (message.json). A citation counts when it comes from a document block (references.json) or from a
    session's comment, message or ask; Sami's own comment does not."""
    ask, comment, message = recorded_v2("ask-thread.json"), recorded_v2("comment.json"), recorded_v2("message.json")
    blocks = recorded_v2("references.json")["items"]

    def cite(kind: str, node: dict, at: str) -> dict:
        ref = f"dispatch://{node['issue_key']}/{kind}/{node['id']}"
        return {"kind": "mentions", "direction": "in", "node": {"kind": kind, "id": node["id"], "ref": ref},
                "created_at": at, "source_seq": 1}

    by_message = cite("message", message, "2026-10-26T05:30:00Z")  # a session's message
    by_sami = cite("comment", comment, "2026-10-25T01:00:00Z")  # Sami's own comment
    api = FakeDispatch([], nodes={n["id"]: n for n in (ask, comment, message)},
                       refs={f"dispatch://{ask['issue_key']}/ask/{ask['id']}": [*blocks, by_message, by_sami]})
    out, author = dc._follow_ups(api, "ask", ask["issue_key"], ask["id"])
    assert author == ask["author"] and "replies" not in ask
    assert out == [*((r["created_at"], f"session reply {r['id']}") for r in ask["thread"]["replies"]
                     if r["author"]["kind"] == "session"),
                   *((b["created_at"], f"cited by {b['node']['ref']}") for b in blocks),
                   (by_message["created_at"], f"cited by {by_message['node']['ref']}")]
    assert api.paths[:2] == [f"/api/v2/asks/{ask['id']}?include=thread",
                             f"/api/v2/references?to=dispatch%3A%2F%2F{ask['issue_key']}%2Fask%2F{ask['id']}"
                             "&limit=200&offset=0"]
    assert {f"/api/v2/messages/{message['id']}", f"/api/v2/comments/{comment['id']}"} <= set(api.paths)
    # A comment: its resolution and its replies are its own members.
    resolved = {**comment, "resolved_at": "2026-10-25T02:00:00Z",
                "replies": [{"id": "r1", "author": ask["author"], "created_at": "2026-10-25T01:30:00Z"}]}
    out, author = dc._follow_ups(FakeDispatch([], nodes={comment["id"]: resolved}), "comment", comment["issue_key"],
                                 comment["id"])
    assert author == comment["author"]
    assert out == [("2026-10-25T02:00:00Z", "resolved"), ("2026-10-25T01:30:00Z", "session reply r1")]


def test_a_text_read_of_a_file_is_a_source_error():
    """GET /api/v2/artifacts/{id}?include=text answers a file with no markdown, where the earlier text route refused it
    (400 NOT_DOCUMENT): reading a file's text stays a SourceError, so the run says NOT READ instead of judging an empty
    document. A document reads as its markdown (artifact-text.json, BET-3's spec)."""
    doc = recorded_v2("artifact-text.json")
    api = FakeDispatch([issue("BET-142", status="backlog", artifacts=[
        {"slug": "audit-md", "id": doc["id"]}, {"slug": "audit-csv", "id": "f1"}])],
        texts={doc["id"]: doc["markdown"]}, files={"f1"})
    assert dc._audit_text(api, ("BET-142", "audit-md")) == doc["markdown"]
    with pytest.raises(SourceError, match="artifact f1 is not a document"):
        dc._audit_text(api, ("BET-142", "audit-csv"))


def test_streams_lead_and_main_number_come_from_the_latest_scoreboard():
    api = FakeDispatch([issue("BET-59", labels=["stream"]), issue("OSSV-142", labels=["stream"])],
                       streams=[{"key": "BET-59", "project": "BET"}, {"key": "OSSV-142", "project": None}],
                       boards={"BET-59": {"lead": {"title": "FRAC", "session": "s-1"},
                                          "numbers": [{"id": "side", "role": "supporting",
                                                       "values": [{"at": "2026-10-27T07:00:00Z", "value": 9}]},
                                                      {"id": "usable-tasks", "role": "main", "name": "Usable tasks",
                                                       "values": [{"at": "2026-10-27T01:35:00Z", "value": 0},
                                                                  {"at": "2026-10-27T04:35:00Z", "value": 0}]}]}})
    assert dc.read_streams(api) == {
        "BET-59": {"project": "BET", "lead": {"title": "FRAC", "session": "s-1"},
                   "main": {"name": "Usable tasks", "at": "2026-10-27T04:35:00Z", "cadence": None}},
        "OSSV-142": {"project": "OSSV", "lead": None, "main": None}}


def test_a_stream_whose_main_number_is_older_than_a_tick_is_flagged_to_its_lead():
    # 2026-10-27: the 07:30Z round printed task making's 01:35Z scoreboard value while the lead's own 07:05Z reading
    # sat in its log, and told the lead to re-read a number it had already read. The scoreboard is what everyone
    # downstream reads, so a stale value there is the stream's state as far as the organization is concerned.
    streams = {"BET-59": {"project": "BET", "lead": {"title": "FRAC", "session": "s-1"},
                          "main": {"name": "Usable tasks", "at": "2026-10-27T01:35:00Z"}},
               "BET-83": {"project": "BET", "lead": None,
                          "main": {"name": "Fresh one", "at": "2026-10-27T07:00:00Z"}},
               "OSSV-142": {"project": "OSSV", "lead": None,
                            "main": {"name": "Another project's", "at": "2026-10-26T01:00:00Z"}}}
    lines = check(FakeDispatch([issue("BET-1", claim=session())]), dc.Scope("BET"), streams=streams,
                  now=datetime(2026, 10, 27, 7, 30, tzinfo=UTC))
    found_lines = found(lines, "STALE-NUMBER")
    assert len(found_lines) == 1
    assert found_lines[0].startswith("BET-59 main number 'Usable tasks' last read 5h")
    assert "2026-10-27T01:35Z" in found_lines[0]
    assert "1 STALE-NUMBER" in lines[-1]


def test_a_main_number_with_a_cadence_is_not_flagged_for_its_age():
    # 2026-10-29: this check told Rocq speed its 4 h old number was stale. The number is a platform grade of 10 fixed
    # trees on two images, 3-4 h of farm time, and no image had changed, so a re-reading would have measured noise.
    # Its scoreboard says what produces the next one ("on each grader image or Rocq build change"). A check that
    # reads a value's age and not the condition that should produce a new one cannot tell a real state from its own
    # definition, which is the fault it exists to catch in other people's numbers.
    streams = {"BET-59": {"project": "BET", "lead": {"title": "FRAC", "session": "s-1"},
                          "main": {"name": "Paced number", "at": "2026-10-27T01:35:00Z"}},
               "BET-83": {"project": "BET", "lead": {"title": "SPEEDCOACH", "session": "s-2"},
                          "main": {"name": "Grade wall time", "at": "2026-10-27T01:35:00Z",
                                   "cadence": "on each grader image or Rocq build change"}}}
    lines = check(FakeDispatch([issue("BET-1", claim=session())]), dc.Scope("BET"), streams=streams,
                  now=datetime(2026, 10, 27, 7, 30, tzinfo=UTC))
    found_lines = found(lines, "STALE-NUMBER")
    assert len(found_lines) == 1
    assert found_lines[0].startswith("BET-59 main number 'Paced number'")
    assert not any("Grade wall time" in line for line in found_lines)


def pr(url: str, state="OPEN", merged=False, draft=False, checks="SUCCESS") -> dict:
    return {"url": url, "state": state, "merged": merged, "isDraft": draft, "title": "", "body": "",
            "headRefName": "", "commits": {"nodes": [{"commit": {"statusCheckRollup": {"state": checks}}}]}}


def test_status_does_not_match_the_work():
    api = FakeDispatch([
        issue("BET-1", status="triage", claim=session()),
        issue("BET-2", status="in_progress", claim=session(), links=["https://github.com/o/r/pull/2"]),
        issue("BET-3", status="in_progress", claim=session(),
              links=["https://github.com/o/r/pull/3", "https://github.com/o/r/pull/4"]),
        issue("BET-4", status="in_progress", claim=session(), links=["https://github.com/o/r/pull/5"]),
        issue("BET-5", status="triage", events=[ev("comment.created", session(), 1, id="c")]),
    ])
    asked = {}

    def github(keys, linked):
        asked.update(keys=keys, linked=linked)
        return {"BET-2": {"https://github.com/o/r/pull/2": pr("https://github.com/o/r/pull/2")},
                "BET-3": {"https://github.com/o/r/pull/3": pr("https://github.com/o/r/pull/3", merged=True,
                                                              state="MERGED"),
                          "https://github.com/o/r/pull/4": pr("https://github.com/o/r/pull/4", state="CLOSED")},
                "BET-4": {"https://github.com/o/r/pull/5": pr("https://github.com/o/r/pull/5", checks="FAILURE")}}

    lines = found(check(api, dc.Scope("BET"), github=github), "STATUS")
    assert asked["keys"] == ["BET-1", "BET-2", "BET-3", "BET-4", "BET-5"]
    assert asked["linked"] == {"BET-2": ["https://github.com/o/r/pull/2"],
                               "BET-3": ["https://github.com/o/r/pull/3", "https://github.com/o/r/pull/4"],
                               "BET-4": ["https://github.com/o/r/pull/5"]}
    assert lines == [
        "BET-1 [triage] title of BET-1: work is running (claimed by live 01a1live); should be in_progress",
        "BET-2 [in_progress] title of BET-2: every delivering PR open and green (o/r#2); should be needs_review",
        "BET-3 [in_progress] title of BET-3: every delivering PR merged (o/r#3); should be testing or done",
        "BET-5 [triage] title of BET-5: work is running (agent comment.created 1h 0m ago); should be in_progress",
    ]


def test_a_proof_part_waiting_in_triage_for_release_is_neither_unowned_nor_running():
    # LINUX lead, 2026-10-26 11:18Z: each 'Linux proof part' / 'Linux proof model part' issue is a Legion root that
    # waits in triage, unclaimed, until the owner-release service releases it; running owners comment on unreleased
    # parts on purpose. Released (a claim, a PR, or out of triage), it is checked like any other issue.
    def part(key: str, title: str, **kw) -> dict:
        return {**issue(key, **kw), "title": title}

    api = FakeDispatch([
        part("BET-1", "Linux proof part k60-p00003: 60 nodes, fs, kernel, mm", status="triage",
             events=[ev("comment.created", session(), 1, id="c1")]),
        part("BET-2", "Linux proof model part k60-c00001: lock root", status="triage"),
        part("BET-3", "Linux proof part k60-p00004: 60 nodes", status="triage", claim=session()),
        part("BET-4", "Linux proof part k60-p00005: 60 nodes", status="in_progress"),
    ])
    lines = check(api, dc.Scope("BET"))
    assert found(lines, "UNOWNED") == ["BET-4 [in_progress] Linux proof part k60-p00005: 60 nodes (no claim)"]
    assert found(lines, "STATUS") == [
        "BET-3 [triage] Linux proof part k60-p00004: 60 nodes: work is running (claimed by live 01a1live); "
        "should be in_progress"]


def test_no_status_write_is_proposed_inside_a_legion_tree():
    # Verified Linux owner line, 2026-10-27 00:17Z: agent comments on a triage child under a `legion` root are its
    # architect explaining why it is NOT released. Legion's "Using Legion" page: the daemon sets back a status that an
    # agent session writes on a running issue of the tree, a move to backlog or icebox stops its workers, and only a
    # person, the Legion controller or the daemon may write it. The same issue outside a Legion tree is still reported.
    url = "https://github.com/o/r/pull/2"
    api = FakeDispatch([
        issue("BET-9", status="in_progress", labels=["legion"]),
        issue("BET-10", status="triage", parent="BET-9", events=[ev("comment.created", session(), 1, id="c1")]),
        issue("BET-2", status="in_progress", claim=session(), labels=["legion"], links=[url]),
        issue("BET-5", status="triage", events=[ev("comment.created", session(), 1, id="c5")]),
    ])
    lines = found(check(api, dc.Scope("BET"), github=lambda keys, linked: {"BET-2": {url: pr(url)}}), "STATUS")
    assert lines == ["BET-5 [triage] title of BET-5: work is running (agent comment.created 1h 0m ago); "
                     "should be in_progress"]


def test_a_child_under_a_live_legion_architect_is_run_by_its_tree():
    # LINUX lead and the INFRA Legion controller, 2026-10-26 11:2xZ: Legion runs a tree's children under its
    # architect's claim (INFRA-366, in progress under INFRA-156's live architect, has no claim of its own). Under any
    # other live claim a child is still unowned (INFRA-353, a child of the chief's INFRA-323, was a real gap), and so
    # is a child whose architect is not running.
    api = FakeDispatch([
        issue("BET-9", claim=session(LIVE, "Legion architect · BET-9")),
        issue("BET-10", status="triage", parent="BET-9"),
        issue("BET-11", status="in_progress", parent="BET-9"),
        issue("BET-20", claim=session(LIVE, "CHIEF: chief of staff")),
        issue("BET-21", status="triage", parent="BET-20"),
        issue("BET-30", claim=session(DEAD, "Legion architect · BET-30")),
        issue("BET-31", status="triage", parent="BET-30"),
    ])
    assert found(check(api, dc.Scope("BET")), "UNOWNED") == [
        "BET-21 [triage] title of BET-21 (no claim)",
        f"BET-30 [in_progress] title of BET-30 (claim by Legion architect · BET-30 since {ago(48)[:16]}Z: not running)",
        "BET-31 [triage] title of BET-31 (no claim)"]


def test_a_legion_claim_that_is_not_running_is_not_unowned_and_prints_one_line():
    # INFRA Legion controller, 2026-10-27 07:29Z: a Legion claim is the tree's identity, held for the tree's whole life
    # and released only when the tree finishes, so Dispatch shows it "not running" whenever the session is suspended,
    # waiting for a slot or its pod is gone. On 2026-10-27 that printed 181 of 504 LINUX lines as unowned — every one
    # expected, since all LINUX pods were stopped at 23:33Z on Sami's order — and sent a lead chasing them.
    api = FakeDispatch([
        issue("BET-40", labels=["legion"], claim=session(DEAD, "Legion architect · BET-40")),
        issue("BET-41", labels=["legion"], claim=session(DEAD, "Legion architect · BET-41")),
        issue("BET-42", claim=session(DEAD, "CHIEF: chief of staff")),
        issue("BET-43", labels=["legion"]),
    ])
    lines = check(api, dc.Scope("BET"))
    # The dead non-Legion claim and the unclaimed legion issue still need an owner; the two trees whose claims are
    # not running do not.
    assert found(lines, "UNOWNED") == [
        f"BET-42 [in_progress] title of BET-42 (claim by CHIEF: chief of staff since {ago(48)[:16]}Z: not running)",
        "BET-43 [in_progress] title of BET-43 (no claim)"]
    not_running = found(lines, "LEGION-CLAIM-NOT-RUNNING")
    assert len(not_running) == 1
    assert not_running[0].startswith("2 legion-labelled issues are held by a Legion claim whose session is not running")
    assert "legion/v1/state" in not_running[0]
    # The summary counts LINES, as it does for every kind: one line here, naming two issues.
    assert "1 LEGION-CLAIM-NOT-RUNNING" in lines[-1]


def test_a_child_of_a_suspended_legion_architect_counts_under_its_claim_not_unowned():
    # INFRA Legion controller, 2026-10-31 21:24Z: during a restart of the Legion pods, INFRA-514's architect claim was
    # suspended and five of its children (no claim of their own) read as unowned, though their implementers worked.
    api = FakeDispatch([
        issue("BET-60", labels=["legion"], claim=session(DEAD, "Legion architect · BET-60")),
        issue("BET-61", parent="BET-60"),
        issue("BET-62", parent="BET-60", claim=session(DEAD, "Legion implementer · BET-62")),
        issue("BET-63", labels=["legion"]),
    ])
    lines = check(api, dc.Scope("BET"))
    # The child of the suspended architect is Legion's; an unclaimed legion issue with no architect above it is not.
    assert found(lines, "UNOWNED") == ["BET-63 [in_progress] title of BET-63 (no claim)"]
    assert found(lines, "LEGION-CLAIM-NOT-RUNNING")[0].startswith("3 legion-labelled issues")


def test_an_admitted_legion_issue_waiting_in_the_daemon_queue_is_not_unowned():
    # INFRA Legion controller, 2026-11-07 05:47Z, on INFRA-1552: the daemon had admitted it (ninth of 136 in the
    # waiting line) and Legion claims an issue only when its architect starts, so `todo` with no claim is the queue,
    # not a drop. Admission is readable on the issue: the daemon's own actor moved the status to todo.
    admit = ev("issue.updated", {"kind": "session", "id": "legion-daemon:BET"}, 1, status="todo", changed=["status"])
    rank = ev("issue.updated", session(LIVE, "Legion controller · BET"), 1, status="todo", changed=["rank"])
    api = FakeDispatch([
        issue("BET-70", status="todo", labels=["legion"], events=[admit, rank]),
        # Not admitted: still in triage, no daemon write. Its tree has not started and nobody holds it.
        issue("BET-71", status="triage", labels=["legion"]),
        # Admitted once, but it moved on and has no claim at all: a real stall, not a place in the line.
        issue("BET-72", status="in_progress", labels=["legion"], events=[admit]),
        # `todo` and unclaimed, but no daemon admission wrote it, and it is no Legion issue.
        issue("BET-73", status="todo", events=[rank]),
    ])
    lines = check(api, dc.Scope("BET", issues=["BET-70", "BET-71", "BET-72", "BET-73"]))
    assert found(lines, "UNOWNED") == [
        "BET-71 [triage] title of BET-71 (no claim)",
        "BET-72 [in_progress] title of BET-72 (no claim)",
        "BET-73 [todo] title of BET-73 (no claim)"]
    queued = found(lines, "LEGION-QUEUED")
    assert len(queued) == 1
    assert queued[0].startswith("1 legion-labelled issues the Legion daemon has admitted wait unclaimed in its queue")
    assert "legion/v1/state" in queued[0]
    assert "1 LEGION-QUEUED" in lines[-1]

def test_a_legion_issue_is_not_asked_for_a_plan_document():
    # Verified Linux lead, 2026-10-27 07:29Z: of 129 LINUX NO-PLAN lines, 125 were `Linux proof part` issues Legion
    # runs, whose plan is the architect's tree, not a document on the issue. Only 4 were real.
    api = FakeDispatch([
        issue("BET-50", labels=["legion"], claim=session()),
        issue("BET-51", parent="BET-50", claim=session()),
        issue("BET-52", claim=session()),
    ])
    assert found(check(api, dc.Scope("BET")), "NO-PLAN") == [
        "BET-52 [in_progress] title of BET-52 (no plan document; claimed by live 01a1live)"]

def test_a_green_pull_request_the_issue_does_not_link_moves_no_status():
    # BET-130, 2026-10-25: a task issue whose deliverable is tasks; its tooling PRs name the key and are green.
    api = FakeDispatch([issue("BET-9", status="in_progress", claim=session())])
    tooling = {"https://github.com/o/r/pull/1414": pr("https://github.com/o/r/pull/1414")}
    lines = found(check(api, dc.Scope("BET"), github=lambda keys, linked: {"BET-9": tooling}), "STATUS")
    assert lines == []


def test_an_issue_whose_spec_sets_its_own_status_rule_is_left_alone():
    spec = {"slug": "spec", "id": "s1", "versions": [{"number": 1}]}
    api = FakeDispatch([issue("BET-9", status="in_progress", claim=session(), artifacts=[spec],
                              links=["https://github.com/o/r/pull/7"])],
                       texts={"s1": "## Problem\n\nThe status moves only on the criteria below, measured on the platform."})
    green = {"https://github.com/o/r/pull/7": pr("https://github.com/o/r/pull/7")}
    lines = found(check(api, dc.Scope("BET"), github=lambda keys, linked: {"BET-9": green}), "STATUS")
    assert lines == []
    # The same issue without that sentence in its spec still gets the line, from its delivering pull request.
    plain = FakeDispatch([issue("BET-9", status="in_progress", claim=session(), artifacts=[spec],
                                links=["https://github.com/o/r/pull/7"])],
                         texts={"s1": "## Problem\n\nPort the grader to the new API."})
    assert found(check(plain, dc.Scope("BET"), github=lambda keys, linked: {"BET-9": green}), "STATUS") == [
        "BET-9 [in_progress] title of BET-9: every delivering PR open and green (o/r#7); should be needs_review",
    ]


def test_status_leaves_an_issue_with_open_children_in_progress():
    # TASKCOACH, 03:53Z: BET-2 indexes the task-type families, 13 of 22 children open; its own PR merging is not done.
    url = "https://github.com/o/r/pull/1"
    api = FakeDispatch([
        issue("BET-2", status="in_progress", claim=session(), links=[url]),
        issue("BET-9", status="in_progress", claim=session(), parent="BET-2"),
        issue("BET-7", status="in_progress", claim=session(), links=[url]),
        issue("BET-8", status="done", parent="BET-7"),
    ])
    merged = {url: pr(url, merged=True, state="MERGED")}
    lines = found(check(api, dc.Scope("BET"), github=lambda keys, linked: {"BET-2": merged, "BET-7": merged}),
                  "STATUS")
    assert lines == ["BET-7 [in_progress] title of BET-7: every delivering PR merged (o/r#1); should be testing or done"]


def test_status_reports_a_failed_github_read_and_the_rest_still_runs():
    def github(keys, linked):
        raise RuntimeError("app token: no key")

    lines = check(FakeDispatch([issue("BET-1")]), dc.Scope("BET"), github=github)
    assert found(lines, "STATUS") == ["check NOT READ for pull requests (app token: no key); claims and comments still read"]
    assert found(lines, "UNOWNED") == ["BET-1 [in_progress] title of BET-1 (no claim)"]
    assert "0 STATUS" in lines[-1]


def test_no_plan():
    api = FakeDispatch([
        issue("BET-1", claim=session()),
        issue("BET-2", claim=session(), artifacts=[{"slug": "plan-week-md", "id": "p2"}]),
        issue("BET-3", claim=session(), artifacts=[{"slug": "plan-old-md", "id": "x"}, {"slug": "plan-md", "id": "p3"}]),
        issue("BET-4", status="icebox", claim=session()),
    ], texts={"p2": "Ship it soon.", "p3": "Ship by Oct 27."})
    assert found(check(api, dc.Scope("BET")), "NO-PLAN") == [
        "BET-1 [in_progress] title of BET-1 (no plan document; claimed by live 01a1live)",
        "BET-2 [in_progress] title of BET-2 (plan dispatch://BET-2/artifact/plan-week-md states neither a date nor "
        "its work items with a state; claimed by live 01a1live)",
    ]


def test_a_plan_that_states_its_work_items_with_a_state_needs_no_date():
    # Sami to the verified-grader lead, 2026-10-29 19:04Z (dispatch://BET-59, comment e4f28bb2): "I'm not interested
    # in you setting dates ... design the work that needs to happen, the dependencies, and then work towards it."
    graph = ("# Plan\n\n## Work graph\n\n"
             "| Item | Depends on | State | Done means |\n| --- | --- | --- | --- |\n"
             "| 1\\. cut the kernel | none | **done**: #1842 | merged |\n"
             "| 2\\. rebuild the versions | 1 | **in flight** | published |\n"
             "| 3\\. deliver them | 2 | blocked by 2 | delivered |\n")
    prose = "# Plan\n\nWe will cut the kernel, then rebuild the versions, then deliver them.\n"
    headerless = ("# Plan\n\n| 1\\. cut the kernel | none | **done** |\n"
                  "| 2\\. rebuild the versions | 1 | **in flight** |\n")
    api = FakeDispatch([
        issue("BET-1", claim=session(), artifacts=[{"slug": "plan-md", "id": "p1"}]),
        issue("BET-2", claim=session(), artifacts=[{"slug": "plan-md", "id": "p2"}]),
        issue("BET-3", claim=session(), artifacts=[{"slug": "plan-md", "id": "p3"}]),
    ], texts={"p1": graph, "p2": prose, "p3": headerless})
    assert found(check(api, dc.Scope("BET")), "NO-PLAN") == [
        "BET-2 [in_progress] title of BET-2 (plan dispatch://BET-2/artifact/plan-md states neither a date nor its "
        "work items with a state; claimed by live 01a1live)",
        "BET-3 [in_progress] title of BET-3 (plan dispatch://BET-3/artifact/plan-md states neither a date nor its "
        "work items with a state; claimed by live 01a1live)",
    ]


def test_a_work_graph_needs_a_state_on_each_item_row():
    # One item with a state is a note, not a plan; a state column with empty cells states nothing.
    one_item = "| Item | State |\n| --- | --- |\n| 1\\. cut the kernel | **done** |\n"
    empty = "| Step | Status |\n| --- | --- |\n| 1\\. cut the kernel |  |\n| 2\\. rebuild |  |\n"
    two_items = "| Step | Status |\n| --- | --- |\n| 1\\. cut the kernel | done |\n| 2\\. rebuild | ready |\n"
    assert dc.is_work_graph(one_item) is False
    assert dc.is_work_graph(empty) is False
    assert dc.is_work_graph(two_items) is True


def test_summary_when_nothing_is_found():
    lines = check(FakeDispatch([issue("BET-1", status="done")]), dc.Scope("BET"))
    # With no re-drive the summary says so: a zero PAST-ACK count must never read as "nothing is past its time".
    assert lines == ["DISPATCH-SUMMARY BET: 0 open BET + 0 other issues read; 0 UNOWNED, 0 QUIET, 0 OVERDUE, "
                     "0 WAITING-ON-US, 0 PAST-ACK, 0 NO-EXECUTOR, 0 STATUS, 0 NO-PLAN; no audit table; "
                     "re-drive off"]


def test_all_streams_runs_each_stream_project_and_scopes_issue_and_audit(capsys):
    streams = [{"key": "OSSV-142", "project": None}, {"key": "BET-59", "project": "BET"},
               {"key": "BET-83", "project": "BET"}]
    api = FakeDispatch([
        issue("BET-1"), issue("OSSV-1"), issue("OSSV-2", status="done"), issue("INFRA-9", status="backlog"),
        issue("BET-59", status="backlog", labels=["stream"]), issue("BET-83", status="backlog", labels=["stream"]),
        issue("OSSV-142", claim=session(), artifacts=[{"slug": "audit-md", "id": "a"}, {"slug": "plan-md", "id": "p"}]),
    ], streams=streams, texts={"a": AUDIT.replace("BET-", "OSSV-"), "p": "due 10-30"})
    code = dc.main(["--all-streams", "--issue", "OSSV:INFRA-9", "--audit", "OSSV-142:audit-md", "--as-of",
                    iso(NOW), "--no-redrive"], api=api, github=no_prs)
    out = capsys.readouterr().out.splitlines()
    assert code == 0
    assert [ln for ln in out if ln.startswith(("==", "DISPATCH-SUMMARY"))] == [
        "== BET (stream BET-59 BET-83) ==",
        "DISPATCH-SUMMARY BET: 3 open BET + 0 other issues read; 1 UNOWNED, 0 QUIET, 0 OVERDUE, 0 WAITING-ON-US, "
        "0 PAST-ACK, 0 NO-EXECUTOR, 0 STATUS, 0 NO-PLAN; no audit table; re-drive off",
        "== OSSV (stream OSSV-142) ==",
        "DISPATCH-SUMMARY OSSV: 2 open OSSV + 1 other issues read; 2 UNOWNED, 1 QUIET, 2 OVERDUE, 0 WAITING-ON-US, "
        "0 PAST-ACK, 0 NO-EXECUTOR, 0 STATUS, 0 NO-PLAN; audit dispatch://OSSV-142/artifact/audit-md: 6 rows, "
        "1 with no date (#5); re-drive off",
    ]
    assert "INFRA-9 [backlog] title of INFRA-9 (no claim)" in found(out, "UNOWNED")
    # The audit row with no issue key belongs to the audit's issue, claimed by a running session.
    assert [ln.split(" | owner: ")[1] for ln in out if ln.startswith("DISPATCH-OVERDUE")] == [
        "no owner", f"live 01a1live ({LIVE})"]
    # Open asks are read for the extra issue's project too, only in the run that covers it.
    assert "/api/v2/asks?state=open&project=INFRA&limit=200&offset=0" in api.paths


def test_a_failed_dispatch_read_fails_that_project_only(capsys):
    streams = [{"key": "OSSV-142", "project": "OSSV"}, {"key": "BET-59", "project": "BET"}]
    api = FakeDispatch([issue("BET-1"), issue("BET-59", status="backlog", labels=["stream"]),
                        issue("OSSV-142", claim=session())], streams=streams, fail={"BET"})
    assert dc.main(["--all-streams", "--no-redrive"], api=api, github=no_prs) == 1
    out = capsys.readouterr().out.splitlines()
    assert out[1].startswith("DISPATCH-SUMMARY BET: NOT READ (SourceError: GET "
                             "/api/v2/issues?project=BET&limit=250&offset=0: HTTP 500")
    assert out[-1].startswith("DISPATCH-SUMMARY OSSV: 1 open OSSV")


def test_a_pull_request_that_only_mentions_the_issue_is_not_its_work():
    # theorem-labs/agent-infra#116 named BET-9 in its body as background ("trees left from the shutdown: BET-9,
    # BET-10") and the check then said BET-9 should be testing or done.
    def pr(url, title="t", body="", branch="b"):
        return {"url": url, "title": title, "body": body, "headRefName": branch}

    class Fake(dc.GitHub):
        def gql(self, fields):
            return {"k0": {"nodes": [
                pr("u/mention", body="Trees left from the 10-17 shutdown: BET-9, BET-10 and BET-12."),
                pr("u/title", title="BET-9: fix the grader"),
                pr("u/branch", branch="bet-9-fix"),
                pr("u/closes", body="Closes dispatch://BET-9."),
                pr("u/partof", body="Part of BET-9"),
                pr("u/other", title="BET-90: something else"),
            ]}}

    assert sorted(Fake()(["BET-9"], {})["BET-9"]) == ["u/branch", "u/closes", "u/partof", "u/title"]

    class Kernel(dc.GitHub):  # CAS, 03:33Z: "linux-4.19.y" and "Linux-4.14" counted as LINUX-4
        def gql(self, fields):
            return {"k0": {"nodes": [
                pr("u/kernel-branch", branch="linux-4.19.y"),
                pr("u/kernel-title", title="Backport the fix to Linux-4.14"),
                pr("u/kernel-closes", body="Fixes linux-4.19.y builds"),
                pr("u/real", title="LINUX-4: check-only integrate gate"),
            ]}}

    assert sorted(Kernel()(["LINUX-4"], {})["LINUX-4"]) == ["u/real"]
