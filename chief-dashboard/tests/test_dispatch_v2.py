"""Every Dispatch call of the chief dashboard is a call of the /api/v2 route map (dispatch://INFRA-4077/artifact/plan-md
v12, "Route map" and "Decisions this plan makes"), and each list is read whole.

A fake transport replaces urllib.request.urlopen, so every request of the page (`collect.collect`, the standup read and
its post), of dispatch-check and of lead-times passes through it. It answers the /api/v2 routes only, in the shapes of
production's answers in tests/data/dispatch_v2: each list as {items, total, limit, offset}, the issue item with no
`route_holder` (it is `reach.route_holder` with include=reach) and artifact rows with no versions, an ask item's replies
under `thread` with include=thread only, a comment's and a message's fields at the top level. Its data is one world
built by copying those rows with new ids. It honours `limit` and `offset` and refuses a limit above the route's
maximum, and each list a program reads in pages holds more rows than two full pages at that maximum, so a program that
reads one page, or stops before `total`, reads too few rows. It runs dispatch_v2_routes.check on each request, so a
route production does not serve or a query key it does not declare gets the answer production gives (404, or 400
QUERY_KEY_UNKNOWN), and it answers any path outside /api/v2 with HTTP 404. It records each request: its method, path,
query keys and POST body keys.

The inventory is the chief-dashboard rows of scripts/tests/dispatch_v2/calls.json. A recorded call matches a row when
its method and the route template that check names are the row's, and its set of query keys is the row's query keys
plus any of its `at_cut` keys (`dispatch_v2_routes.signatures`). Each program's test asserts, in this order, that no
call left /api/v2, that the fake served every call, that the program raised nothing, that each call is a row of the
program's part of the route map and each row of that part was called, and then that what the program read is what all
three pages hold. The last tests fail on a row no test of this module called, and on a list read by offset whose later
pages do not send the instant of its first page (CutDispatch)."""

from __future__ import annotations

import contextlib
import copy
import email.message
import hashlib
import http
import io
import json
import re
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_dashboard import NoGitHub

from chief_dashboard import collect, lead_times, model, sessions, sources, standup, v2_model, videos
from chief_dashboard import dispatch_check as dc
from chief_dashboard.plan import pacific_day

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts" / "tests"))
import dispatch_v2_routes  # noqa: E402 - found through the path above
from dispatch_v2_routes import params_of, signature, signatures  # noqa: E402

FIXTURES = Path(__file__).parent / "data" / "dispatch_v2"
PROGRAM = "chief-dashboard"
SERVER = "https://dispatch.test"
TOKEN = "dsp_test_token"
V2 = "/api/v2"
NOW = datetime(2026, 11, 30, 18, 0, tzinfo=UTC)  # 10:00 Pacific: the day's plan was fixed at 09:00
SAMI = "sami@theorem.dev"
OTHER = "jason@theorem.dev"
N = 405  # the rows of a list whose route's maximum limit is 200: three pages at that limit
STANDUP_ISSUE = "INFRA-460"


def fixture(name: str):
    return json.loads((FIXTURES / name).read_text())


LISTS = fixture("lists.json")
ISSUE = fixture("issue-bet-3.json")
REACH_NONE = fixture("issue-bet-75-reach.json")["reach"]
INFRA_49 = fixture("issue-infra-49-reach.json")
EVENTS = fixture("events-bet-3.json")
FILE_VERSIONS = fixture("versions-bet-83-explainer.json")
DOC_VERSIONS = fixture("versions-bet-74-plan.json")
DOC_VERSION = fixture("version-bet-74-plan.json")
ARTIFACT_TEXT = fixture("artifact-text.json")
BY_SLUG = fixture("artifact-by-slug-text.json")
ASKS = fixture("asks-infra.json")
ASK = fixture("ask-thread.json")
COMMENT = fixture("comment.json")
MESSAGE = fixture("message.json")
REFERENCES = fixture("references.json")
THREAD = fixture("messages-infra-460.json")
POSTED = fixture("post-message.json")  # the 201 answer of the standup POST, from the local stack
ROOT = THREAD["items"][1]["id"]  # the standup room's root message, the one with replies

ISSUE_ITEM = list(ISSUE)  # the members of the issue item, in production's order
ISSUE_ROW = list(LISTS["issues"]["items"][0])  # the members of a row of the issues list
ARTIFACT_ITEM = [k for k in ARTIFACT_TEXT if k != "markdown"]  # the members of the artifact item

# Each list route's (default limit, maximum limit), as production's GET /api/v2 names them (plan.md v12, "First"). The
# plan records no maximum for an issue's artifacts list, so the fake sets none there.
BOUNDS = {**dispatch_v2_routes.BOUNDS, "/api/v2/issues/{key}/artifacts": (20, None)}
CLOSED = ("done", "icebox")


def iso(t: datetime) -> str:
    return t.isoformat().replace("+00:00", "Z")


def parse(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def uid(*parts) -> str:
    return str(uuid.UUID(bytes=hashlib.sha256("/".join(map(str, parts)).encode()).digest()[:16]))


def clone(row: dict, **over) -> dict:
    out = copy.deepcopy(row)
    out.update(over)
    return out


def session(sid: str, title: str) -> dict:
    actor = copy.deepcopy(EVENTS["items"][0]["actor"])
    actor["id"] = sid
    actor["origin"]["session_title"] = title
    return actor


USER = copy.deepcopy(COMMENT["author"])  # Sami, as a person
LEAD = uid("session", "lead")  # the task-making stream's lead, first on the agents list
LANE = uid("session", "lane")  # the session that claims BET-1, last on the agents list
ASKER = uid("session", "asker")  # the session whose ask Sami answered
OPENER = uid("session", "opener")  # the session that opened every other ask
C2_BODY = "Please post the access-log counts of the move."
AUDIT = ("# Delivery audit\n\n| \\# | What you asked | Owner | Delivered by (UTC) |\n|---|---|---|---|\n"
         "| 1 | Ship INFRA-49 | LEAD | 11-29 |\n| 2 | Ship BET-1 | LEAD | 12-20 |\n")


# --- the world ------------------------------------------------------------------------------------------------------


@dataclass
class World:
    """One Dispatch, as the fake serves it. `issues` is in the order the issues list serves them."""

    projects: list[dict] = field(default_factory=list)
    agents: list[dict] = field(default_factory=list)
    issues: dict[str, dict] = field(default_factory=dict)  # key: the issue's members, its artifact ids, its reach
    events: dict[str, list[dict]] = field(default_factory=dict)
    artifacts: dict[str, dict] = field(default_factory=dict)  # id: {issue_key, row, versions, content}
    asks: list[dict] = field(default_factory=list)  # the open asks, in the order their list serves them
    ask_items: dict[str, dict] = field(default_factory=dict)  # id: the ask item, with its thread
    comments: dict[str, dict] = field(default_factory=dict)
    messages: dict[str, dict] = field(default_factory=dict)
    references: dict[str, list[dict]] = field(default_factory=dict)  # dispatch:// ref: the rows that cite it
    threads: dict[str, list[dict]] = field(default_factory=dict)  # issue key: its root messages, with their replies
    posted: list[dict] = field(default_factory=list)  # each message posted: its issue, id and body
    ids: dict[str, str] = field(default_factory=dict)  # the ids a test names
    next_event: int = 1

    def add_issue(self, key: str, *, status: str = "backlog", priority: int | None = 2, resolved: int | None = 2,
                  labels=(), parent: str | None = None, assignee: str | None = SAMI, claim: dict | None = None,
                  title: str | None = None, created: datetime = NOW - timedelta(days=60),
                  updated: datetime = NOW - timedelta(days=30), reach: dict | None = None) -> None:
        self.issues[key] = {
            "key": key, "number": int(key.rsplit("-", 1)[1]), "title": title or f"Title of {key}", "status": status,
            "priority": priority, "resolved_priority": resolved, "labels": list(labels), "parent": parent,
            "assignee": assignee, "claim": claim, "external_links": [], "created_at": iso(created),
            "updated_at": iso(updated), "artifacts": [], "reach": copy.deepcopy(reach or REACH_NONE)}
        self.events[key] = []

    def add_event(self, key: str, type_: str, actor: dict, at: datetime, **payload) -> None:
        self.events[key].append(clone(EVENTS["items"][0], id=self.next_event, issue_key=key,
                                      project=key.rsplit("-", 1)[0], seq=len(self.events[key]) + 1, type=type_,
                                      actor=actor, created_at=iso(at), payload=payload))
        self.next_event += 1

    def add_artifact(self, key: str, slug: str, name: str, kind: str,
                     versions: list[tuple[datetime, bytes | str]]) -> str:
        """An artifact of KEY; each version is (time, content): bytes for a file, markdown for a document."""
        aid = uid("artifact", key, slug)
        rows, content = [], {}
        for n, (at, body) in enumerate(versions, 1):
            raw = body if isinstance(body, bytes) else body.encode()
            if kind == "file":
                rows.append(clone(FILE_VERSIONS["items"][0], number=n, created_at=iso(at), size=len(raw),
                                  sha256=hashlib.sha256(raw).hexdigest()))
            else:
                rows.append(clone(DOC_VERSIONS["items"][0], number=n, created_at=iso(at), size=len(raw)))
            content[n] = body
        row = clone(ISSUE["artifacts"][0], id=aid, slug=slug, name=name, kind=kind, latest_version=len(rows),
                    version_count=len(rows))
        self.artifacts[aid] = {"issue_key": key, "row": row, "versions": rows, "content": content}
        self.issues[key]["artifacts"].append(aid)
        return aid

    def artifact(self, key: str, slug: str) -> dict:
        return next(a for a in self.artifacts.values() if a["issue_key"] == key and a["row"]["slug"] == slug)

    def row(self, key: str) -> dict:
        """The issue as a row of the issues list."""
        return {k: copy.deepcopy(self.issues[key][k]) for k in ISSUE_ROW}

    def item(self, key: str) -> dict:
        """The issue item, as GET /api/v2/issues/{key} answers it."""
        rec, out = self.issues[key], {}
        for k in ISSUE_ITEM:
            if k == "last_seq":
                out[k] = len(self.events[key])
            elif k == "artifacts":
                out[k] = [copy.deepcopy(self.artifacts[a]["row"]) for a in rec["artifacts"]]
            else:
                out[k] = copy.deepcopy(rec[k])
        return out


def build() -> World:
    """The world every test reads. Each list a program reads in pages holds three pages at the route's maximum limit,
    and a row the program's result depends on sits on each page: Sami's stream issues (one per page of the stream
    list, the full one on the last), the open asks waiting on an agent, the projects BET (second page) and INFRA
    (last), the session that claims BET-1 (last page of the agents), the session's citation of Sami's comment (last
    page of its references), the finishing event of BET-7 (last page of its events) and the first dated version of
    its plan (last page), the newest scoreboard version (last page), which alone holds the plan of the day."""
    w = World()
    fills = [f"FILL{n:03d}" for n in range(N - 2)]
    w.projects = [clone(LISTS["projects"]["items"][0], key=k, name=f"Project {k}")
                  for k in [*fills[:250], "BET", *fills[250:], "INFRA"]]
    titles = {LEAD: "TASKCOACH: task making lead", LANE: "LANE: the BET-1 lane"}
    sids = [LEAD, *(uid("agent", n) for n in range(N - 2)), LANE]
    w.agents = [clone(LISTS["agents"]["items"][0], session_id=s, title=titles.get(s, f"Agent {n}"),
                      last_activity=iso(NOW - timedelta(minutes=n))) for n, s in enumerate(sids)]

    # The issues, in list order: 503 open `stream` issues (500 of them another person's) and 7 more of BET, so the
    # stream list and BET's list each run to a third page at 250 rows.
    others = [f"BET-{1000 + n}" for n in range(500)]

    def theirs(keys):
        for k in keys:
            w.add_issue(k, labels=["stream"], assignee=OTHER)

    w.add_issue("BET-59", labels=["stream"])
    theirs(others[:249])
    w.add_issue("BET-60", labels=["stream"])
    theirs(others[249:499])
    w.add_issue("BET-1", status="in_progress", updated=NOW - timedelta(hours=1),
                claim={"actor": session(LANE, titles[LANE]), "at": iso(NOW - timedelta(hours=48))})
    w.add_issue("BET-3", updated=NOW - timedelta(hours=8))
    w.add_issue("BET-142")
    w.add_issue("BET-250", status="in_progress", priority=1, resolved=1, parent="BET-83")
    w.add_issue("BET-251", status="todo", priority=None, resolved=1, parent="BET-250")
    w.add_issue("BET-252", status="todo", priority=None, resolved=None)
    w.add_issue("BET-7", status="done", labels=["infra"], created=NOW - timedelta(days=6),
                updated=NOW - timedelta(days=1))
    theirs(others[499:])
    w.add_issue("BET-83", labels=["stream"], priority=0, resolved=0)
    w.add_issue("INFRA-49", status=INFRA_49["status"], priority=INFRA_49["priority"], resolved=INFRA_49["priority"],
                title=INFRA_49["title"], assignee=INFRA_49["assignee"], reach=INFRA_49["reach"])
    w.add_issue(STANDUP_ISSUE)

    # BET-83: the scoreboard, uploaded every 15 minutes over five UTC days; the newest names the lead and the plan
    # of the day, whose item names INFRA-49. Two explainers: one with a document script, one with a file script.
    boards = []
    for n in range(N):
        at = NOW - timedelta(minutes=15 * (N - 1 - n))
        board = {"schema": "stream-scoreboard/1.1", "stream": "task-making", "name": "Task making", "project": "BET",
                 "issue": "BET-83", "numbers": [{"id": "usable", "name": "Usable task types", "role": "main",
                                                 "values": [{"at": iso(at), "value": n}]}]}
        if n == N - 1:
            board["lead"] = {"title": "TASKCOACH", "session": LEAD}
            board["today"] = {"date": pacific_day(NOW).isoformat(),
                              "items": [{"what": "Move the dashboard to the v2 routes", "issue": "INFRA-49"}]}
        boards.append((at, json.dumps(board).encode()))
    w.ids["scoreboard"] = w.add_artifact("BET-83", "scoreboard-json", "scoreboard.json", "file", boards)
    shown = [parse(v["created_at"]) for v in FILE_VERSIONS["items"]]
    w.add_artifact("BET-83", "explainer-mp4", "explainer.mp4", "file",
                   [(t, f"explainer.mp4 version {n}\n".encode()) for n, t in enumerate(shown, 1)])
    w.add_artifact("BET-83", "explainer-script-md", "explainer-script.md", "doc",
                   [(t, BY_SLUG["items"][0]["markdown"]) for t in shown])
    w.add_artifact("BET-83", "explainer-aengus-mp4", "explainer-aengus.mp4", "file",
                   [(NOW - timedelta(days=2), b"explainer-aengus.mp4 version 1\n")])
    w.add_artifact("BET-83", "explainer-aengus-script-md", "explainer-aengus-script.md", "file",
                   [(NOW - timedelta(days=2), b"---\ntitle: Aengus workflow\n---\n")])

    # BET-1: claimed by the session last on the agents list, active an hour ago, with a dated plan.
    w.add_event("BET-1", "comment.created", session(LANE, titles[LANE]), NOW - timedelta(hours=1),
                id=uid("comment", "lane"), body="The route move is in review.")
    w.add_artifact("BET-1", "plan-md", "plan.md", "doc",
                   [(NOW - timedelta(days=2), "# Plan\n\nShip the route move by 2026-12-31.\n")])

    # BET-3: two comments and an answer of Sami's that nothing on BET-3 followed. A session's message cites the
    # first, on the last page of its references; a session replied in the answered ask's thread; the second comment
    # nobody followed.
    c1, c2, a1 = uid("comment", 1), uid("comment", 2), uid("ask", "answered")
    cites_comment, cites_ask, cites_message = uid("comment", "cites"), uid("ask", "cites"), uid("message", "cites")
    w.ids.update(C1=c1, C2=c2, A1=a1, RM=cites_message)
    at_c1, at_c2, at_a1 = NOW - timedelta(hours=10), NOW - timedelta(hours=9), NOW - timedelta(hours=8)
    w.add_event("BET-3", "issue.created", session(OPENER, "OPENER: the BET-3 lane"), NOW - timedelta(hours=30),
                status="backlog")
    w.add_event("BET-3", "comment.created", copy.deepcopy(USER), at_c1, id=c1, body="Is the route move on v2 yet?")
    w.add_event("BET-3", "comment.created", copy.deepcopy(USER), at_c2, id=c2, body=C2_BODY)
    w.add_event("BET-3", "ask.answered", copy.deepcopy(USER), at_a1, id=a1, author={"kind": "session", "id": ASKER},
                question="Merge the route move?", answer={"selected": ["Yes"], "text": None})
    for cid, at in ((c1, at_c1), (c2, at_c2), (cites_comment, NOW - timedelta(hours=6))):
        w.comments[cid] = clone(COMMENT, id=cid, issue_key="BET-3", created_at=iso(at))
    sami_reply, session_reply = ASK["thread"]["replies"][0], ASK["thread"]["replies"][1]
    asker = session(ASKER, "ASKER: the lane that asked")
    w.ask_items[a1] = clone(ASK, id=a1, issue_key="BET-3", author=asker, state="answered",
                            created_at=iso(NOW - timedelta(hours=12)), ref=f"dispatch://BET-3/ask/{a1}",
                            thread={"replies": [
                                clone(sami_reply, id=uid("reply", 1), created_at=iso(at_a1)),
                                clone(session_reply, id=uid("reply", 2), author=copy.deepcopy(asker),
                                      created_at=iso(NOW - timedelta(hours=7)))]})
    w.ask_items[cites_ask] = clone(ASK, id=cites_ask, issue_key="BET-3", author=copy.deepcopy(USER), state="answered",
                                   created_at=iso(NOW - timedelta(hours=6)),
                                   ref=f"dispatch://BET-3/ask/{cites_ask}", thread={"replies": []})
    w.messages[cites_message] = clone(MESSAGE, id=cites_message, issue_key="BET-3",
                                      author=session(OPENER, "OPENER: the BET-3 lane"),
                                      created_at=iso(NOW - timedelta(hours=5)))
    mention = REFERENCES["items"][0]  # a document block that mentions the node

    def cite(n: int, kind: str, node_id: str, at: datetime) -> dict:
        node = clone(mention["node"], kind=kind, id=node_id, issue_key="BET-3", project="BET",
                     ref=f"dispatch://BET-3/{kind}/{node_id}")
        return clone(mention, node=node, created_at=iso(at), source_seq=n)

    w.references[f"dispatch://BET-3/comment/{c1}"] = [
        cite(0, "comment", cites_comment, NOW - timedelta(hours=6)),  # Sami's own: no follow-up
        cite(1, "ask", cites_ask, NOW - timedelta(hours=6)),  # Sami's own: no follow-up
        *(clone(mention, node=clone(mention["node"], id=f"BET-1203/spec#{uid('block', n)}"),
                created_at=iso(NOW - timedelta(hours=20)), source_seq=n) for n in range(2, N - 1)),  # before it
        cite(N - 1, "message", cites_message, NOW - timedelta(hours=5)),  # a session's: it follows the comment
    ]

    # BET-142: the audit table. Its first row names an issue of the last project on the projects list.
    w.ids["audit"] = w.add_artifact("BET-142", "audit-md", "audit.md", "doc", [(NOW - timedelta(days=3), AUDIT)])

    # BET-7: finished a day ago, its finishing event the last of three pages of events; claimed 5 days ago; its plan's
    # first version that holds a date is the first of the last page of versions.
    start = NOW - timedelta(days=5)
    lane7 = session(OPENER, "OPENER: the BET-7 lane")
    w.add_event("BET-7", "issue.created", lane7, start, status="todo")
    w.add_event("BET-7", "issue.claimed", lane7, start + timedelta(hours=1), status="todo")
    for n in range(N - 3):
        w.add_event("BET-7", "comment.created", lane7, start + timedelta(hours=2, minutes=10 * n),
                    id=uid("bet-7", n), body=f"Step {n} is done.")
    w.add_event("BET-7", "issue.updated", lane7, NOW - timedelta(days=1), status="done")
    w.add_artifact("BET-7", "plan-md", "plan.md", "doc",
                   [(start + timedelta(minutes=5 * n),
                     "# Plan\n\nThe work, in order.\n" if n < N - 5 else "# Plan\n\nDelivered by 2026-11-28.\n")
                    for n in range(N)])

    # The open asks of BET: three pages, on a child of the stream issue, a grandchild and an issue with no priority.
    # Three wait on an agent, one on each page.
    for n in range(N):
        key = "BET-252" if n == N - 1 else "BET-251" if n % 10 == 5 else "BET-250"
        aid, rec = uid("open-ask", n), w.issues[key]
        at = iso(NOW - timedelta(minutes=n + 1))
        w.asks.append(clone(ASKS["items"][0], id=aid, issue_key=key, question=f"Ask {n} on {key}: which option?",
                            created_at=at, waiting_on="agent" if n in (0, 200, N - 1) else "human",
                            ref=f"dispatch://{key}/ask/{aid}", priority=rec["priority"],
                            issue={"key": key, "title": rec["title"], "assignee": rec["assignee"]}))
        w.ask_items[aid] = clone(ASK, id=aid, issue_key=key, author=session(OPENER, "OPENER: the asking lane"),
                                 state="open", created_at=at, ref=f"dispatch://{key}/ask/{aid}", thread={"replies": []})

    # The standup room: its root with its three replies, and 404 more roots.
    w.threads[STANDUP_ISSUE] = [copy.deepcopy(THREAD["items"][1])] + [
        clone(THREAD["items"][0], id=uid("root", n), body=f"Line {n} said in the room.\n",
              created_at=iso(NOW - timedelta(minutes=N - n))) for n in range(1, N)]
    return w


def decision_3(asks: list[dict], w: World) -> list[dict]:
    """Open asks in the order the earlier API gave them (plan decision 3): the resolved priority of the ask's issue,
    unset last, then created_at, then id."""
    def key(a: dict):
        p = w.issues[a["issue_key"]]["resolved_priority"]
        return p is None, p or 0, a["created_at"], a["id"]
    return sorted(asks, key=key)


# --- the fake transport ---------------------------------------------------------------------------------------------


def on_v2(path: str) -> bool:
    return path == V2 or path.startswith(V2 + "/")


@dataclass(frozen=True)
class Call:
    method: str
    url: str
    path: str
    query: frozenset[str]
    body: tuple[str, ...] | None  # the keys of a JSON object body
    route: str | None  # the route template of routes.json that serves it; None where none does
    status: int
    error: str | None = None  # why the fake refused it

    @property
    def on_v2(self) -> bool:
        return on_v2(self.path)

    @property
    def signature(self) -> tuple:
        return self.method, self.route, self.query


class Answer(Exception):
    """An error answer, in production's shape (scripts/tests/dispatch_v2/query-key-unknown.json: code and error)."""

    def __init__(self, status: int, code: str, error: str) -> None:
        super().__init__(error)
        self.status, self.payload = status, {"code": code, "error": error}


def page(route: str, rows: list, query: dict, **extra) -> tuple[int, dict]:
    default, maximum = BOUNDS[route]
    try:
        limit, offset = int(query.get("limit", default)), int(query.get("offset", 0))
    except ValueError as e:
        raise Answer(400, "QUERY_INVALID", f"fake: limit and offset are integers ({e})") from e
    if limit < 1 or offset < 0 or (maximum is not None and limit > maximum):
        raise Answer(400, "QUERY_INVALID", f"fake: limit {limit} is outside 1 to {maximum}, or offset {offset} < 0")
    return 200, {**extra, "items": rows[offset:offset + limit], "total": len(rows), "limit": limit, "offset": offset}


def includes(query: dict, served: set[str]) -> set[str]:
    got = {v for v in query.get("include", "").split(",") if v}
    if extra := got - served:
        raise Answer(400, "QUERY_INVALID", f"fake: include={','.join(sorted(extra))} is not served here "
                                           f"(it serves {', '.join(sorted(served))})")
    return got


def lookup(mapping: dict, key, what: str):
    if key not in mapping:
        raise Answer(404, "NOT_FOUND", f"fake: no {what} {key}")
    return mapping[key]


class Response(io.BytesIO):
    """What urlopen returns: the body with its status and headers, a context manager as http.client's response is."""

    def __init__(self, url: str, status: int, data: bytes, kind: str) -> None:
        super().__init__(data)
        self.url, self.status, self.code = url, status, status
        self.headers = email.message.Message()
        self.headers["Content-Type"] = kind

    def getcode(self) -> int:
        return self.status

    def geturl(self) -> str:
        return self.url

    def info(self):
        return self.headers


# (method, route template): (the handler, the query keys it serves). A key the route declares and the fake does not
# serve is refused, so the fake never answers a filter it ignored.
SERVED = {
    ("GET", "/api/v2/projects"): ("projects", {"limit", "offset"}),
    ("GET", "/api/v2/agents"): ("agents", {"limit", "offset"}),
    ("GET", "/api/v2/issues"): ("issues", {"label", "open", "project", "limit", "offset"}),
    ("GET", "/api/v2/issues/{key}"): ("issue", {"include"}),
    ("GET", "/api/v2/issues/{key}/events"): ("events", {"after", "limit", "offset"}),
    ("GET", "/api/v2/issues/{key}/artifacts"): ("issue_artifacts", {"slug", "include", "limit", "offset"}),
    ("GET", "/api/v2/issues/{key}/messages"): ("messages", {"limit", "offset"}),
    ("POST", "/api/v2/issues/{key}/messages"): ("post_message", set()),
    ("GET", "/api/v2/artifacts/{id}"): ("artifact", {"include"}),
    ("GET", "/api/v2/artifacts/{id}/versions"): ("versions", {"sort", "limit", "offset"}),
    ("GET", "/api/v2/artifacts/{id}/versions/{number}"): ("version", set()),
    ("GET", "/api/v2/asks"): ("asks", {"state", "project", "limit", "offset"}),
    ("GET", "/api/v2/asks/{id}"): ("ask", {"include"}),
    ("GET", "/api/v2/comments/{id}"): ("comment", set()),
    ("GET", "/api/v2/messages/{id}"): ("message", set()),
    ("GET", "/api/v2/references"): ("references", {"to", "limit", "offset"}),
}


class FakeDispatch:
    """urllib.request.urlopen for one World: it serves its /api/v2 routes and records every request."""

    def __init__(self, world: World) -> None:
        self.w = world
        self.calls: list[Call] = []

    def urlopen(self, request, data=None, timeout=None, **_):
        if not isinstance(request, urllib.request.Request):
            request = urllib.request.Request(request, data=data)
        url, method = request.full_url, request.get_method()
        parts = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
        body = json.loads(request.data) if request.data else None
        seen = {"method": method, "url": url, "path": parts.path, "query": frozenset(query),
                "body": tuple(sorted(body)) if isinstance(body, dict) else None}
        if f"{parts.scheme}://{parts.netloc}" != SERVER:
            self.calls.append(Call(**seen, route=None, status=0, error="a request outside Dispatch"))
            raise urllib.error.URLError(f"fake: {url} is not Dispatch")
        if request.get_header("Authorization") != f"Bearer {TOKEN}":
            return self._answer(Call(**seen, route=None, status=401, error="fake: no bearer token"),
                                {"code": "UNAUTHORIZED", "error": "fake: no bearer token"})
        if not on_v2(parts.path):
            error = "fake: not an /api/v2 route; it serves /api/v2 only"
            return self._answer(Call(**seen, route=None, status=404, error=error),
                                {"code": "NOT_FOUND", "error": error})
        try:
            route = dispatch_v2_routes.check(method, url, body)
        except dispatch_v2_routes.QueryKeyUnknown as e:
            return self._answer(Call(**seen, route=None, status=400, error=str(e)),
                                {"code": "QUERY_KEY_UNKNOWN", "error": str(e)})
        except AssertionError as e:
            return self._answer(Call(**seen, route=None, status=404, error=str(e)), {"code": "NOT_FOUND", "error": str(e)})
        template = route["path"]
        name, keys = SERVED.get((method, template), (None, set()))
        try:
            if name is None:
                raise Answer(404, "NOT_FOUND", f"fake: it serves no {method} {template}")
            if extra := sorted(set(query) - keys):
                raise Answer(400, "QUERY_KEY_UNKNOWN", f"fake: it does not serve the query key {', '.join(extra)} "
                                                       f"of {method} {template}")
            status, payload = getattr(self, name)(params_of(template, parts.path), query, body)
        except Answer as a:
            return self._answer(Call(**seen, route=template, status=a.status, error=a.payload["error"]), a.payload)
        return self._answer(Call(**seen, route=template, status=status), payload)

    def _answer(self, call: Call, payload):
        self.calls.append(call)
        if isinstance(payload, bytes):
            data, kind = payload, "application/octet-stream"
        else:
            data, kind = json.dumps(payload).encode(), "application/json"
        if call.status >= 400:
            headers = email.message.Message()
            headers["Content-Type"] = kind
            raise urllib.error.HTTPError(call.url, call.status, http.HTTPStatus(call.status).phrase, headers,
                                         io.BytesIO(data))
        return Response(call.url, call.status, data, kind)

    # --- the routes ---

    def projects(self, p, q, body):
        return page("/api/v2/projects", self.w.projects, q)

    def agents(self, p, q, body):
        return page("/api/v2/agents", self.w.agents, q)

    def issues(self, p, q, body):
        rows = [self.w.row(k) for k in self.w.issues]
        if "label" in q:
            rows = [r for r in rows if q["label"] in r["labels"]]
        if "open" in q:
            if q["open"] not in ("true", "false"):
                raise Answer(400, "QUERY_INVALID", f"fake: open={q['open']} is neither true nor false")
            rows = [r for r in rows if (r["status"] not in CLOSED) == (q["open"] == "true")]
        if "project" in q:
            rows = [r for r in rows if r["key"].rsplit("-", 1)[0] == q["project"]]
        return page("/api/v2/issues", rows, q)

    def issue(self, p, q, body):
        rec = lookup(self.w.issues, p["key"], "issue")
        item = self.w.item(p["key"])
        if "reach" in includes(q, {"reach"}):
            item["reach"] = copy.deepcopy(rec["reach"])
        return 200, item

    def events(self, p, q, body):
        lookup(self.w.issues, p["key"], "issue")
        try:
            after = int(q.get("after", 0))
        except ValueError as e:
            raise Answer(400, "QUERY_INVALID", f"fake: after is an integer ({e})") from e
        return page("/api/v2/issues/{key}/events", [e for e in self.w.events[p["key"]] if e["seq"] > after], q)

    def issue_artifacts(self, p, q, body):
        rec = lookup(self.w.issues, p["key"], "issue")
        text = "text" in includes(q, {"text"})
        rows = []
        for aid in rec["artifacts"]:
            art = self.w.artifacts[aid]
            if "slug" in q and art["row"]["slug"] != q["slug"]:
                continue
            row = copy.deepcopy(art["row"])
            if text and row["kind"] == "doc":
                row["markdown"] = art["content"][row["latest_version"]]
            rows.append(row)
        return page("/api/v2/issues/{key}/artifacts", rows, q)

    def messages(self, p, q, body):
        lookup(self.w.issues, p["key"], "issue")
        return page("/api/v2/issues/{key}/messages", self.w.threads.get(p["key"], []), q)

    def post_message(self, p, q, body):
        lookup(self.w.issues, p["key"], "issue")
        if not isinstance(body, dict) or not isinstance(body.get("body"), str) \
                or set(body) - {"body", "in_reply_to", "actor"}:
            raise Answer(400, "BODY_INVALID", "fake: CreateMessageInput takes body (required), in_reply_to and "
                                              f"actor, not {body!r:.200}")
        mid = uid("posted", len(self.w.posted))
        self.w.posted.append({"issue": p["key"], "id": mid, **body})
        return 201, clone(POSTED, id=mid)  # the captured answer, with this message's id

    def artifact(self, p, q, body):
        art = lookup(self.w.artifacts, p["id"], "artifact")
        values = {**art["row"], "issue_key": art["issue_key"]}
        item = {k: values[k] for k in ARTIFACT_ITEM}
        if "text" in includes(q, {"text"}) and art["row"]["kind"] == "doc":
            item["markdown"] = art["content"][art["row"]["latest_version"]]
        return 200, item

    def versions(self, p, q, body):
        art = lookup(self.w.artifacts, p["id"], "artifact")
        order = q.get("sort", "number")
        if order not in ("number", "-number"):
            raise Answer(400, "QUERY_INVALID", f"fake: sort={order} is not served (number or -number)")
        rows = art["versions"] if order == "number" else art["versions"][::-1]
        return page("/api/v2/artifacts/{id}/versions", rows, q)

    def version(self, p, q, body):
        art = lookup(self.w.artifacts, p["id"], "artifact")
        try:
            n = int(p["number"])
        except ValueError as e:
            raise Answer(400, "PATH_INVALID", f"fake: a version number is an integer ({e})") from e
        content = lookup(art["content"], n, f"version of artifact {p['id']}")
        if art["row"]["kind"] == "doc":  # a document's version answers JSON (version-bet-74-plan.json)
            return 200, clone(DOC_VERSION, markdown=content, number=n, created_at=art["versions"][n - 1]["created_at"])
        return 200, content  # a file's version answers its bytes

    def asks(self, p, q, body):
        if q.get("state") != "open":
            raise Answer(400, "QUERY_INVALID", f"fake: it serves the open asks only (state=open), not {q.get('state')}")
        rows = [a for a in self.w.asks if "project" not in q or a["issue_key"].rsplit("-", 1)[0] == q["project"]]
        return page("/api/v2/asks", rows, q, as_of=iso(NOW))

    def ask(self, p, q, body):
        item = copy.deepcopy(lookup(self.w.ask_items, p["id"], "ask"))
        if "thread" not in includes(q, {"thread"}):
            item.pop("thread", None)
        return 200, item

    def comment(self, p, q, body):
        return 200, lookup(self.w.comments, p["id"], "comment")

    def message(self, p, q, body):
        return 200, lookup(self.w.messages, p["id"], "message")

    def references(self, p, q, body):
        m = re.fullmatch(r"dispatch://(([A-Z][A-Z0-9]*)-\d+)/(\w+)/([^/]+)", q.get("to", ""))
        if not m:
            raise Answer(400, "QUERY_INVALID", f"fake: it serves references to=dispatch://KEY/KIND/ID only, not "
                                               f"{q.get('to')!r}")
        node = {"kind": m[3], "id": m[4], "issue_key": m[1], "project": m[2], "ref": q["to"]}
        return page("/api/v2/references", self.w.references.get(q["to"], []), q, node=node)


# --- the programs ---------------------------------------------------------------------------------------------------

INVENTORY = [r for r in dispatch_v2_routes.calls() if r["program"] == PROGRAM]
# Each program's part of the route map, by the row id's first letters: S and V the page (ST the standup room), D
# dispatch-check, L lead-times.
PARTS = {"page": ("S", "V"), "dispatch-check": ("D",), "lead-times": ("L",)}
RECORDED: dict[str, list[Call]] = {}  # each program's calls, for the last test


def rows_of(part: str) -> list[dict]:
    return [r for r in INVENTORY if r["id"].startswith(PARTS[part])]


@dataclass
class Run:
    fake: FakeDispatch
    got: dict = field(default_factory=dict)  # what each program returned
    raised: list[BaseException] = field(default_factory=list)

    def attempt(self, name: str, fn) -> None:
        try:
            self.got[name] = fn()
        except Exception as e:  # noqa: BLE001 - asserted after the calls, so a refused call is named first
            self.raised.append(e)


def install(tmp_path: Path, monkeypatch, make: type[FakeDispatch] = FakeDispatch) -> FakeDispatch:
    fake = make(build())
    monkeypatch.setattr(urllib.request, "urlopen", fake.urlopen)
    config = tmp_path / "envoy.json"
    config.write_text(json.dumps({"dispatch": {"enabled": True, "serverUrl": SERVER, "token": TOKEN}}))
    monkeypatch.setattr(sources, "ENVOY_CONFIG", config)
    monkeypatch.setattr(standup, "ENVOY_CONFIG", config)
    return fake


class FrozenClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


class Silent:
    def mp3(self, voice, text):
        return b"ID3"


def install_page(tmp_path: Path, monkeypatch, make: type[FakeDispatch] = FakeDispatch) -> FakeDispatch:
    """`install`, with the page's own inputs fixed: its clock and owner, no stream overrides, no session of this
    machine, and the standup room."""
    fake = install(tmp_path, monkeypatch, make)
    (tmp_path / "pilot").mkdir()
    monkeypatch.setattr(collect, "datetime", FrozenClock)
    monkeypatch.setattr(collect, "OWNER", SAMI)
    monkeypatch.setattr(collect, "REGISTRY", tmp_path / "streams.json")
    monkeypatch.setattr(collect, "PILOT_STATE", tmp_path / "pilot")
    monkeypatch.setattr(sessions, "read", lambda errors: None)
    monkeypatch.setattr(sessions, "read_envoy", lambda errors: None)
    monkeypatch.setattr(standup, "ISSUE", STANDUP_ISSUE)
    monkeypatch.setattr(standup, "ROOT", ROOT)
    return fake


def run_page(tmp_path: Path, monkeypatch, make: type[FakeDispatch] = FakeDispatch) -> Run:
    fake = install_page(tmp_path, monkeypatch, make)
    run = Run(fake)
    run.attempt("snap", lambda: collect.collect(collect.VersionCache(), videos=videos.VideoStore(tmp_path / "videos"),
                                                prs=NoGitHub()))
    run.attempt("lines", lambda: standup.read_thread(sources.Dispatch(), STANDUP_ISSUE))

    def post() -> dict:
        room = standup.Room(tmp_path / "room", dispatch=sources.Dispatch(), send=None, speech=Silent(),
                            sessions=lambda: [])
        return room._post_message(f"{standup.SAMI_MARK}\n\nGood morning.")

    run.attempt("posted", post)
    RECORDED["page"] = fake.calls
    return run


def run_dispatch_check(tmp_path: Path, monkeypatch, make: type[FakeDispatch] = FakeDispatch) -> Run:
    fake = install(tmp_path, monkeypatch, make)
    monkeypatch.setattr(dc, "OPERATOR", SAMI)
    run = Run(fake)
    out, err = io.StringIO(), io.StringIO()

    def main() -> int:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return dc.main(["--project", "BET", "--audit", "BET-142:audit-md", "--as-of", iso(NOW), "--no-redrive"],
                           api=sources.Dispatch(), github=lambda keys, linked: {})

    run.attempt("code", main)
    run.got["out"], run.got["err"] = out.getvalue().splitlines(), err.getvalue()
    RECORDED["dispatch-check"] = fake.calls
    return run


def run_lead_times(tmp_path: Path, monkeypatch, make: type[FakeDispatch] = FakeDispatch) -> Run:
    fake = install(tmp_path, monkeypatch, make)
    run = Run(fake)
    run.attempt("projects", lambda: lead_times.stream_projects(sources.Dispatch()))
    run.attempt("data", lambda: lead_times.read_project(sources.Dispatch(), "BET", NOW - timedelta(days=7), NOW))
    RECORDED["lead-times"] = fake.calls
    return run


SCENARIOS = {"page": run_page, "dispatch-check": run_dispatch_check, "lead-times": run_lead_times}


def described(calls: list[Call], n: int = 4) -> str:
    return "; ".join(f"{c.method} {c.url}" + (f": HTTP {c.status}: {c.error}" if c.error else "") for c in calls[:n])


def assert_on_v2(run: Run, part: str) -> None:
    """Every call of the program is an /api/v2 call the fake served, the program raised nothing, each call is a row of
    its part of the route map and each row of that part was called."""
    calls = run.fake.calls
    outside = [c for c in calls if not c.on_v2]
    assert not outside, f"{len(outside)} of {len(calls)} calls are not /api/v2 calls: {described(outside)}"
    failed = [c for c in calls if c.status >= 400 or c.status == 0]
    assert not failed, f"{len(failed)} of {len(calls)} calls were refused: {described(failed)}"
    if run.raised:
        raise run.raised[0]
    rows = rows_of(part)
    known = set().union(*map(signatures, rows))
    unknown = sorted({f"{c.method} {c.route} with {sorted(c.query)}" for c in calls if c.signature not in known})
    assert not unknown, f"calls that are no row {rows[0]['id']} to {rows[-1]['id']} of calls.json: {unknown}"
    made = {c.signature for c in calls}
    missing = [r["id"] for r in rows if not signatures(r) & made]
    assert not missing, f"rows of calls.json the {part} did not call: {missing}"


# --- the tests ------------------------------------------------------------------------------------------------------

# Each row's call with values of the world: the issue, artifact or node it names, and its query keys.
SAMPLE_KEY = {"/api/v2/issues/{key}/events": "BET-7", "/api/v2/issues/{key}/messages": STANDUP_ISSUE}
SAMPLE_ID = {"/api/v2/artifacts/{id}": "audit", "/api/v2/asks/{id}": "A1", "/api/v2/comments/{id}": "C1",
             "/api/v2/messages/{id}": "RM"}
INCLUDE = {"/api/v2/issues/{key}": "reach", "/api/v2/artifacts/{id}": "text", "/api/v2/asks/{id}": "thread",
           "/api/v2/issues/{key}/artifacts": "text"}
MEMBER = {"S2r": "reach", "D7": "markdown", "D11": "thread", "V2": "markdown"}  # what include= adds, which it reads
PAGED_BY_AFTER = {"L3"}  # read in pages by `after` (route map L3); D5 reads one page by design


def sample(row: dict, w: World) -> tuple[str, dict | None]:
    path = row["path"]
    filled = (path.replace("{key}", SAMPLE_KEY.get(path, "BET-83"))
              .replace("{id}", w.ids[SAMPLE_ID.get(path, "scoreboard")]).replace("{number}", "1"))
    maximum = (BOUNDS.get(path) or (0, None))[1]
    values = {"limit": "1" if row["id"] == "S7-newest" else str(maximum or 20), "offset": "0", "label": "stream",
              "open": "true", "project": "BET", "state": "open", "include": INCLUDE.get(path, ""),
              "slug": "explainer-script-md", "sort": "-number", "to": f"dispatch://BET-3/comment/{w.ids['C1']}",
              "after": "0"}
    query = urllib.parse.urlencode({k: values[k] for k in row["query"]})
    body = ({"body": "Good morning.", "in_reply_to": ROOT, "actor": {"kind": "session", "id": standup.CHIEF_SESSION}}
            if row["method"] == "POST" else None)
    return f"{SERVER}{filled}" + (f"?{query}" if query else ""), body


@pytest.mark.parametrize("row", INVENTORY, ids=[r["id"] for r in INVENTORY])
def test_the_fake_serves_each_row(row, tmp_path, monkeypatch):
    fake = install(tmp_path, monkeypatch)
    url, body = sample(row, fake.w)
    request = urllib.request.Request(url, data=json.dumps(body).encode() if body else None, method=row["method"],
                                     headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=5) as r:
        status, kind, data = r.status, r.headers["Content-Type"], r.read()
    assert (fake.calls[-1].signature, fake.calls[-1].status) == (signature(row), status)
    assert status == (201 if row["method"] == "POST" else 200)
    if kind != "application/json":  # a file's version: its bytes
        assert data
        return
    got = json.loads(data)
    assert isinstance(got, dict) and got
    if row["method"] == "GET" and row["path"] in BOUNDS:  # a list
        assert got["items"] and got["offset"] == 0, got
        if "offset" in row["query"] or row["id"] in PAGED_BY_AFTER:  # read in pages: three at the route's maximum
            assert 2 * got["limit"] == 2 * BOUNDS[row["path"]][1] < got["total"], (got["total"], got["limit"])
    if row["id"] in MEMBER:
        assert MEMBER[row["id"]] in (got["items"][0] if "items" in got else got)


def test_the_fake_answers_only_v2_and_refuses_what_production_refuses(tmp_path, monkeypatch):
    """The control of the tests below: a call outside /api/v2, an undeclared query key and a route production does not
    serve each get an error answer and are recorded as refused."""
    fake = install(tmp_path, monkeypatch)
    cases = [(f"{SERVER}/api/projects", 404, "not an /api/v2 route"),  # a path outside /api/v2
             (f"{SERVER}/api/v2/issues?updated_since=2026-11-30T00:00:00Z", 400, "declares no query key updated_since"),
             (f"{SERVER}/api/v2/artifacts/A/text", 404, "no route of routes.json")]
    for url, status, why in cases:
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": f"Bearer {TOKEN}"}), timeout=5)
        assert e.value.code == status
        assert (fake.calls[-1].url, fake.calls[-1].status) == (url, status)
        assert why in fake.calls[-1].error


def test_the_page_reads_every_call_on_v2(tmp_path, monkeypatch):
    run = run_page(tmp_path, monkeypatch)
    assert_on_v2(run, "page")
    w, snap = run.fake.w, run.got["snap"]
    assert snap["errors"] == []
    assert snap.get("dispatch_api") == 2  # decision 5: the snapshot says it holds v2 rows
    # What the program read, counted against what all three pages hold; then each list in full.
    rows = w.artifacts[w.ids["scoreboard"]]["versions"]
    board = snap["scoreboards"]["BET-83"]
    said = [m["id"] for root in w.threads[STANDUP_ISSUE] for m in [root, *root["replies"]]]
    samis = [k for k, r in w.issues.items() if "stream" in r["labels"] and r["assignee"] == SAMI]
    assert {"streams": len(snap["stream_issues"]), "projects": len(snap["projects"]),
            "scoreboard versions": len(board["versions"]), "asks": len(snap["asks"]), "agents": len(snap["agents"]),
            "plan issues": len(snap["plan_issues"]), "explainers": len(snap["explainers"]["BET-83"]),
            "standup lines": len(run.got["lines"])} == {
        "streams": len(samis), "projects": len(w.projects), "scoreboard versions": len(rows), "asks": len(w.asks),
        "agents": len(w.agents), "plan issues": 1, "explainers": 2, "standup lines": len(said)}
    # Sami's three stream issues, one on each page of the stream list.
    assert [s["key"] for s in snap["stream_issues"]] == samis
    assert sorted(snap["projects"]) == sorted(p["key"] for p in w.projects)
    # Every version of the scoreboard; the newest of each UTC day and the newest overall with their files.
    assert [(v["number"], v["created_at"]) for v in board["versions"]] == [(r["number"], r["created_at"]) for r in rows]
    newest_of_day = {r["created_at"][:10]: r["number"] for r in rows}
    assert len(newest_of_day) >= 3
    kept = sorted({*newest_of_day.values(), rows[-1]["number"]})
    assert [v["number"] for v in board["versions"] if "data" in v] == kept
    assert snap["scoreboards"]["BET-59"]["versions"] == snap["scoreboards"]["BET-60"]["versions"] == []
    # Every open ask, in decision 3's order, and the issues they sit on, up the parent chain.
    assert [a["id"] for a in snap["asks"]] == [a["id"] for a in decision_3(w.asks, w)]
    assert sorted(snap["ask_issues"]) == ["BET-250", "BET-251", "BET-252", "BET-83"]
    assert sorted(snap["agents"]) == sorted(a["session_id"] for a in w.agents)
    # The issue the plan of the day names (in the newest scoreboard version only), with its route holder from reach.
    assert snap["plan_issues"] == {"INFRA-49": {
        "key": "INFRA-49", "title": INFRA_49["title"], "status": INFRA_49["status"], "priority": INFRA_49["priority"],
        "assignee": INFRA_49["assignee"], "claim": None, "route_holder": INFRA_49["reach"]["route_holder"],
        "external_links": []}}
    # Both explainers at their newest version, downloaded and checked against its sha256, with their scripts' titles.
    want = []
    for stem, title in (("explainer", videos.front_matter_title(BY_SLUG["items"][0]["markdown"])),
                        ("explainer-aengus", "Aengus workflow")):
        v = w.artifact("BET-83", f"{stem}-mp4")["versions"][-1]
        want.append({"stem": stem, "name": f"{stem}.mp4", "uploaded": v["created_at"], "size": v["size"],
                     "sha": v["sha256"], "title": title})
    assert [{k: r.get(k) for k in want[0]} for r in snap["explainers"]["BET-83"]] == want
    assert snap["explainers"]["BET-59"] == snap["explainers"]["BET-60"] == []
    # The standup room: every root of the three pages and each reply; the post's body and answer.
    assert sorted(ln.id for ln in run.got["lines"]) == sorted(said)
    posts = [c for c in run.fake.calls if c.method == "POST"]
    assert [(c.route, c.body) for c in posts] == [("/api/v2/issues/{key}/messages", ("actor", "body", "in_reply_to"))]
    assert [(p["issue"], p["in_reply_to"], p["id"]) for p in w.posted] == [
        (STANDUP_ISSUE, ROOT, run.got["posted"]["id"])]


def test_a_refresh_reads_a_versions_list_again_only_when_its_mark_moves(tmp_path, monkeypatch):
    """The page's VersionCache holds the scoreboard's versions list against its artifact row's (latest_version,
    version_count): a second refresh with the same row reads no page of that list, and a refresh after a new version
    reads the whole list again."""
    fake = install_page(tmp_path, monkeypatch)
    cache, store = collect.VersionCache(), videos.VideoStore(tmp_path / "videos")
    art = fake.w.artifacts[fake.w.ids["scoreboard"]]
    listed = f"{V2}/artifacts/{fake.w.ids['scoreboard']}/versions"

    def refresh() -> list[Call]:
        """The calls of one refresh that read a page of the scoreboard's versions list."""
        before = len(fake.calls)
        snap = collect.collect(cache, videos=store, prs=NoGitHub())
        assert snap["errors"] == []
        return [c for c in fake.calls[before:] if c.path == listed]

    assert len(refresh()) == 3  # three pages at the route's maximum
    assert refresh() == []
    n = art["row"]["latest_version"] + 1
    art["versions"].append(clone(art["versions"][-1], number=n, created_at=iso(NOW)))
    art["content"][n] = art["content"][n - 1]
    art["row"].update(latest_version=n, version_count=n)
    assert len(refresh()) == 3


def expected_dispatch_check(w: World) -> list[str]:
    lead = f"stream BET-83 lead TASKCOACH ({LEAD})"

    def owner(key: str) -> str:
        return lead if key in ("BET-250", "BET-251") else "no owner"

    lines = [f"DISPATCH-UNOWNED BET-250 [in_progress] {w.issues['BET-250']['title']} (no claim) | owner: {lead}",
             'DISPATCH-OVERDUE #1 Ship INFRA-49 (owner LEAD; due 11-29 23:59Z, 18h 1m ago; "11-29"; INFRA-49 icebox) '
             "| owner: no owner"]
    for a in decision_3([a for a in w.asks if a["waiting_on"] == "agent"], w):
        waited = dc.age(dc.ts(a["created_at"]), NOW)  # the page's as_of is NOW
        lines.append(f"DISPATCH-WAITING-ON-US {a['issue_key']} ask waiting on an agent for {waited}: {a['question']} "
                     f"({SERVER}/issues/{a['issue_key']}/asks/{a['id']}) | owner: {owner(a['issue_key'])}")
    c2 = w.comments[w.ids["C2"]]
    lines.append(f"DISPATCH-WAITING-ON-US BET-3 comment by sami {dc.age(dc.ts(c2['created_at']), NOW)} ago, unanswered "
                 f"and unresolved: {C2_BODY} ({SERVER}/issues/BET-3/comments/{c2['id']}) | owner: no owner")
    n_open = sum(1 for k, r in w.issues.items() if k.startswith("BET-") and r["status"] not in CLOSED)
    lines.append(f"DISPATCH-SUMMARY BET: {n_open} open BET + 0 other issues read; 1 UNOWNED, 0 QUIET, 1 OVERDUE, "
                 "4 WAITING-ON-US, 0 PAST-ACK, 0 NO-EXECUTOR, 0 STATUS, 0 NO-PLAN; audit "
                 "dispatch://BET-142/artifact/audit-md: 2 rows, 0 with no date (); re-drive off")
    return lines


def test_dispatch_check_reads_every_call_on_v2(tmp_path, monkeypatch):
    """BET-1's claim holder is last on the agents list, so BET-1 is not unowned; the stream BET-83 is last on the
    stream list and its newest scoreboard names the lead that owns BET-250; INFRA, the audit's issue's project, is last
    on the projects list; the session's citation of Sami's first comment is last on its references and a session's
    reply to his answer is in the ask's thread, so only his second comment waits; the open asks waiting on an agent are
    one on each page; BET's open issues run to the third page of its list."""
    run = run_dispatch_check(tmp_path, monkeypatch)
    assert_on_v2(run, "dispatch-check")
    assert (run.got["code"], run.got["err"]) == (0, "")
    assert run.got["out"] == expected_dispatch_check(run.fake.w)


def test_lead_times_reads_every_call_on_v2(tmp_path, monkeypatch):
    run = run_lead_times(tmp_path, monkeypatch)
    assert_on_v2(run, "lead-times")
    w = run.fake.w
    assert run.got["projects"] == {"BET": sorted(k for k, r in w.issues.items() if "stream" in r["labels"])}
    data = run.got["data"]
    assert data["keys"] == {k for k in w.issues if k.startswith("BET-")}
    events, dated = w.events["BET-7"], w.artifact("BET-7", "plan-md")["versions"][N - 5]
    assert data["issues"] == [{
        "key": "BET-7", "title": w.issues["BET-7"]["title"], "labels": ["infra"],
        "start": dc.ts(events[1]["created_at"]), "by": "claim", "end": dc.ts(events[-1]["created_at"]),
        "reached": "done",
        "plan": {"slug": "plan-md", "set": dc.ts(dated["created_at"]),
                 "due": datetime(2026, 11, 28, 23, 59, tzinfo=UTC)}}]


def test_every_inventory_row_was_recorded(tmp_path, monkeypatch):
    """Runs after the programs' tests: a chief-dashboard row of calls.json that no program called on /api/v2 fails it.
    A program whose test did not run here (a run with -k) is run first, so a run that called nothing cannot pass."""
    assert INVENTORY, f"{dispatch_v2_routes.CALLS} holds no {PROGRAM} row"
    assert [r["id"] for r in INVENTORY if not any(r["id"].startswith(PARTS[p]) for p in PARTS)] == []
    for part, run in SCENARIOS.items():
        if part not in RECORDED:
            (tmp_path / part).mkdir()
            run(tmp_path / part, monkeypatch)
    made = {c.signature for calls in RECORDED.values() for c in calls if c.on_v2 and 200 <= c.status < 300}
    missing = [r["id"] for r in INVENTORY if not signatures(r) & made]
    assert not missing, f"rows of calls.json that no program called on /api/v2: {missing}"


# The routes of the lists that a row of calls.json reads at one cut (its `at_cut`).
CUT_ROUTES = {(r["method"], r["path"]) for r in INVENTORY if r.get("at_cut")}


def query_of(call: Call) -> dict[str, str]:
    return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(call.url).query, keep_blank_values=True))


def read_of(call: Call) -> tuple[str, frozenset]:
    """The list a call reads a page of: its path, and its query but for the page's own keys (limit, offset, as_of)."""
    return call.path, frozenset((k, v) for k, v in query_of(call).items() if k not in ("limit", "offset", "as_of"))


class CutDispatch(FakeDispatch):
    """FakeDispatch whose lists answer at a cut, as a route that declares `as_of` does (dispatch://INFRA-4771's R6):
    the first page of each read of a list on a route of CUT_ROUTES names an instant of its own in `Dispatch-As-Of`
    (CUTS, by the id of its Call). A later page sent with `as_of` is answered as the present is: the world does not
    change."""

    def __init__(self, world: World) -> None:
        super().__init__(world)
        self.cuts: dict[int, str] = {}
        self.lock = threading.Lock()

    def _answer(self, call: Call, payload):
        answer = super()._answer(call, payload)
        query = query_of(call)
        if (call.method, call.route) in CUT_ROUTES and query.get("offset", "0") == "0" and "as_of" not in query:
            with self.lock:
                instant = self.cuts[id(call)] = (NOW + timedelta(microseconds=len(self.cuts) + 1)).isoformat()
            answer.headers["Dispatch-As-Of"] = instant
        return answer


def later_pages_off_the_cut(fake: CutDispatch) -> list[str]:
    """Each later page of a list on a route of CUT_ROUTES that does not send, as `as_of`, the instant that the first
    page of its read (the last first page of the same list before it) named."""
    out = []
    for n, call in enumerate(fake.calls):
        if (call.method, call.route) not in CUT_ROUTES or query_of(call).get("offset", "0") == "0":
            continue
        first = next((c for c in reversed(fake.calls[:n]) if read_of(c) == read_of(call)
                      and query_of(c).get("offset", "0") == "0"), None)
        if first is None or query_of(call).get("as_of") != fake.cuts.get(id(first)):
            out.append(f"{call.method} {call.url}")
    return out


def declare_cuts(monkeypatch) -> None:
    """`as_of` declared on each route of CUT_ROUTES (`dispatch_v2_routes.cut_routes`), and served there by the fake."""
    table = dispatch_v2_routes.cut_routes()
    monkeypatch.setattr(dispatch_v2_routes, "routes", lambda: table)
    for route in CUT_ROUTES:
        name, keys = SERVED[route]
        monkeypatch.setitem(SERVED, route, (name, keys | {"as_of"}))


def test_every_list_read_by_offset_sends_the_cut(tmp_path, monkeypatch):
    """Each program's run again (the page, dispatch-check, lead-times) against CutDispatch, with `as_of` declared on
    each route of CUT_ROUTES (`dispatch_v2_routes.cut_routes`; the fake serves it there too): each `at_cut` row of the
    program is recorded with a first page and a later page, each later page of a list on those routes sends its read's
    instant, and each read of `sources.read_pages` passes the `uses` of its row. A whole-list read by offset that does
    not go through the reader fails it."""
    declare_cuts(monkeypatch)
    reads: list[tuple[str, dict, object]] = []
    original = sources.read_pages

    def recording(get_page, path, query, *rest, **kw):
        reads.append((path, dict(query), rest[0] if rest else kw.get("uses")))
        return original(get_page, path, query, *rest, **kw)

    monkeypatch.setattr(sources, "read_pages", recording)
    monkeypatch.setattr(dc, "read_pages", recording)
    for part, scenario in SCENARIOS.items():
        reads.clear()
        (tmp_path / part).mkdir()
        run = scenario(tmp_path / part, monkeypatch, CutDispatch)
        assert_on_v2(run, part)
        calls, rows = run.fake.calls, [r for r in rows_of(part) if r.get("at_cut")]
        assert rows, f"the {part} reads no list at one cut"
        short = [r["id"] for r in rows
                 if not any(c.signature == signature(r) and query_of(c).get("offset") == "0" for c in calls)
                 or not any(c.signature in signatures(r) - {signature(r)} for c in calls)]
        assert short == [], f"rows the {part} read at one cut with no first page or no later page: {short}"
        off = later_pages_off_the_cut(run.fake)
        assert off == [], f"{len(off)} later pages of the {part} that do not send their read's instant: {off[:4]}"
        unlike = []
        for path, query, uses in reads:
            full = path if path.startswith(V2) else f"{V2}/{path}"
            page = urllib.parse.urlencode({**query, "limit": 1, "offset": 0})
            route = dispatch_v2_routes.check("GET", f"{SERVER}{full}?{page}")["path"]
            found = [r for r in rows if signature(r) == ("GET", route, frozenset(query) | {"limit", "offset"})]
            if len(found) != 1 or uses is None or set(uses) != set(found[0]["uses"]):
                unlike.append(f"{full} with {sorted(query)}: uses {uses}, rows {[(r['id'], r['uses']) for r in found]}")
        assert unlike == [], f"reads of the {part} whose `uses` is not their row's: {unlike}"


class LeftOutDispatch(CutDispatch):
    """CutDispatch whose later page sent with `as_of` is answered at that cut: each row without every member that the
    `uses` of its call's row of calls.json, one of ROWS, leaves out, each named in Dispatch-As-Of-Absent in
    production's form (`/items/*/<member>`, dispatch_v2_routes.absent_header). LEFT records, by row id, the members it
    left out of a row of each row's later pages."""

    def __init__(self, world: World, rows: list[dict]) -> None:
        super().__init__(world)
        self.rows = rows
        self.left: dict[str, set[str]] = {}

    def _answer(self, call: Call, payload):
        if (call.method, call.route) not in CUT_ROUTES or "as_of" not in query_of(call) or call.status != 200:
            return super()._answer(call, payload)
        (row,) = [r for r in self.rows if call.signature in signatures(r)]
        unused = sorted({m for item in payload["items"] for m in item} - set(row["uses"]))
        with self.lock:
            self.left.setdefault(row["id"], set()).update(unused)
        if not unused:
            return super()._answer(call, payload)
        header = dispatch_v2_routes.absent_header(*unused)
        answer = super()._answer(call, {**payload, "items": dispatch_v2_routes.left_out(payload["items"], header)})
        answer.headers["Dispatch-As-Of-Absent"] = header
        return answer


def lead_on_the_last_page(w: World) -> World:
    """W with the stream's lead (LEAD) moved from the first page of the agents list to its last, so the page shows a
    member of a session row that a later page holds."""
    w.agents.append(w.agents.pop(0))
    return w


def run_lead_times_main(tmp_path: Path, monkeypatch, make: type[FakeDispatch] = FakeDispatch) -> Run:
    """lead-times' command over every stream's project: its status, its output and its errors."""
    fake = install(tmp_path, monkeypatch, make)
    run = Run(fake)
    out, err = io.StringIO(), io.StringIO()

    def main() -> int:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            return lead_times.main(["--all-streams"], api=sources.Dispatch(), prs=lambda since, now: [], now=NOW)

    run.attempt("code", main)
    run.got["out"], run.got["err"] = out.getvalue().splitlines(), err.getvalue()
    return run


def shown(part: str, run: Run) -> dict[str, object]:
    """What the program shows, by name: the page's errors, its two models of its snapshot and the standup room's lines;
    dispatch-check's and lead-times' status, output and errors."""
    if part == "page":
        snap = run.got["snap"]
        return {"errors": snap["errors"], "model.build": model.build(snap, NOW, NOW - timedelta(days=1), "yesterday"),
                "v2_model.build": v2_model.build(snap, NOW), "standup.read_thread": run.got["lines"]}
    return {"status": run.got["code"], "stdout": run.got["out"], "stderr": run.got["err"]}


def test_a_cut_that_leaves_out_every_unused_member_changes_no_output(tmp_path, monkeypatch):
    """Each set of calls.json's `uses` holds every member its program reads. Each program runs twice over one world, in
    which each list read at one cut holds, on a later page, a row the program's output reads: against FakeDispatch,
    whole; and against LeftOutDispatch, whose first page of each list on a route of CUT_ROUTES names an instant and
    whose later pages at that instant leave out every member outside their row's `uses`. The program reads each list
    once, at the cut, and shows the same: a member it reads that its set leaves out changes its output or raises."""
    declare_cuts(monkeypatch)
    runs = {"page": run_page, "dispatch-check": run_dispatch_check, "lead-times": run_lead_times_main}
    for part, scenario in runs.items():
        rows = [r for r in rows_of(part) if r.get("at_cut")]
        (tmp_path / part / "whole").mkdir(parents=True)
        (tmp_path / part / "cut").mkdir()
        whole = scenario(tmp_path / part / "whole", monkeypatch, lambda w: FakeDispatch(lead_on_the_last_page(w)))
        cut = scenario(tmp_path / part / "cut", monkeypatch,
                       lambda w, rows=rows: LeftOutDispatch(lead_on_the_last_page(w), rows))
        assert [repr(e) for e in whole.raised + cut.raised] == [], f"the {part} raised"
        fake = cut.fake
        assert sorted(fake.left) == sorted(r["id"] for r in rows), f"the {part}'s lists with a later page at the cut"
        assert any(fake.left.values()), f"the cut left out no member of a row the {part} read"
        firsts: dict[tuple, int] = {}
        for c in fake.calls:
            if (c.method, c.route) in CUT_ROUTES and query_of(c).get("offset", "0") == "0":
                firsts[read_of(c)] = firsts.get(read_of(c), 0) + 1
        again = sorted(f"{path} {sorted(query)}: {n} first pages" for (path, query), n in firsts.items() if n != 1)
        assert again == [], f"lists the {part} read again: {again}"
        got, want = shown(part, cut), shown(part, whole)
        differ = {name: got[name] for name in want if got[name] != want[name]}
        assert list(differ) == [], f"the {part} at the cut, which left out {fake.left}, shows {str(differ)[:3000]}"
