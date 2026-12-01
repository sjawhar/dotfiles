#!/usr/bin/env python3
"""The reflect skill's extract-dispatch-human.py reads Dispatch's /api/v2 (dispatch://INFRA-4077, route map rows E1 to
E4): every project, every issue of each project, and every event of each issue updated at or after --since, each list
read whole.

Technique: load the script as a module by path, as test_reflect_dispatch_settings.py does, and run its main() with a
fake urllib.request.urlopen. The fake answers in the shapes of production's answers (chief-dashboard/tests/data/
dispatch_v2: lists.json for the projects and issues lists, events-bet-3.json for an issue's events), one page at a
time: it honours limit, offset and after, and refuses a limit above the route's largest. It runs
dispatch_v2_routes.check on each call, so a call production does not serve gets 404 and an undeclared query key gets
production's 400 QUERY_KEY_UNKNOWN, and it records each call. The projects fill two pages at the script's limit, one
project's issues two pages and one issue's events two pages, so a script that reads one page of a list reads too
little. main() reads an environment that names the fake and nothing else but PATH, so the caller's DISPATCH_URL and
token are never read; PATH stays because the script reads DISPATCH_URL with scripts/http-url, which needs bun."""

from __future__ import annotations

import contextlib
import copy
import email.message
import importlib.util
import io
import itertools
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Container
from dataclasses import dataclass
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
    signature,
    signatures,
)

DOTFILES = Path(__file__).resolve().parents[2]
SCRIPT = DOTFILES / "plugins" / "sjawhar" / "skills" / "reflect" / "scripts" / "extract-dispatch-human.py"
SHAPES = DOTFILES / "chief-dashboard" / "tests" / "data" / "dispatch_v2"

spec = importlib.util.spec_from_file_location("extract_dispatch_human_reads", SCRIPT)
assert spec is not None and spec.loader is not None
reflect = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reflect)

PROGRAM = "extract-dispatch-human"
SERVER = "https://dispatch.test"
TOKEN = "dsp_test_token"
SINCE = "2026-11-20T00:00:00Z"
SAMI = {"kind": "user", "id": "sami@theorem.dev"}
OTHER = {"kind": "user", "id": "tewaro@theorem.dev"}
PROJECTS, ISSUES, EVENTS = "/api/v2/projects", "/api/v2/issues", "/api/v2/issues/{key}/events"
# Each route the fake serves, with the query keys it serves. A key the route declares and the fake does not serve is
# refused, so the fake never answers a filter it ignored.
SERVED = {PROJECTS: {"limit", "offset"}, ISSUES: {"project", "limit", "offset"}, EVENTS: {"after", "limit"}}

LISTS = json.loads((SHAPES / "lists.json").read_text())
EVENT = json.loads((SHAPES / "events-bet-3.json").read_text())["items"][0]  # a session's child.status event
# Production's 400 answer to an undeclared query key (dispatch_v2/query-key-unknown.json): it names `updated_since`.
REFUSAL = json.loads((dispatch_v2_routes.DATA / "query-key-unknown.json").read_text())
BUSY = "AHXV6"  # a project of lists.json, on the first page of projects, whose issues fill two pages
LAST = "ZLAST"  # the project alone on the second page of projects
_ids = itertools.count(1)


def project_rows() -> list[dict]:
    """Two pages at the largest limit: the projects lists.json holds, filler, and LAST alone on the second page."""
    rows = copy.deepcopy(LISTS["projects"]["items"])
    rows += [{"key": f"FILL{n}", "name": f"Filler project {n}"} for n in range(BOUNDS[PROJECTS][1] - len(rows))]
    return rows + [{"key": LAST, "name": "The project on the second page"}]


def issue(key: str, updated_at: str) -> dict:
    return {**copy.deepcopy(LISTS["issues"]["items"][0]), "key": key, "updated_at": updated_at}


# BUSY's issues fill a page and part of the next; one updated since SINCE is on each page. LAST has one issue.
UPDATED = {3: "2026-11-25T12:00:00.123456Z", 255: "2026-11-27T01:02:03.4Z"}
ISSUE_ROWS = {
    BUSY: [issue(f"{BUSY}-{n}", UPDATED.get(n, "2026-11-01T00:00:00.5Z")) for n in range(1, 261)],
    LAST: [issue(f"{LAST}-1", "2026-11-26T00:00:00Z")],
}


def event(key: str, seq: int, created_at: str, kind: str = "child.status", actor: dict | None = None,
          payload: dict | None = None) -> dict:
    return {**copy.deepcopy(EVENT), "id": next(_ids), "issue_key": key, "project": key.rsplit("-", 1)[0], "seq": seq,
            "type": kind, "actor": actor or copy.deepcopy(EVENT["actor"]), "created_at": created_at,
            "payload": payload if payload is not None else copy.deepcopy(EVENT["payload"])}


# The events the script keeps, in created_at order, and the events of Sami's issues it leaves out.
KEPT = [
    event(f"{BUSY}-3", 50, "2026-11-21T10:00:00.5Z", "ask.answered", SAMI,
          {"question": "Where does state live?", "answer": {"selected": ["Postgres", "git"], "text": "both"}}),
    event(f"{BUSY}-3", 210, "2026-11-22T09:00:00Z", "comment.created", SAMI,
          {"body": "Why is this on the second page?", "ask_question": "Is every page read?"}),
    event(f"{BUSY}-255", 199, "2026-11-23T08:00:00Z", "message.created", SAMI, {"body": "An issue of 200 events."}),
    event(f"{LAST}-1", 2, "2026-11-24T07:00:00Z", "comment.edited", SAMI,
          {"body": "On the second page of projects.", "anchor": {"quote": "a quoted line"}}),
]
LEFT_OUT = [
    event(f"{BUSY}-3", 10, "2026-11-10T00:00:00Z", "comment.created", SAMI, {"body": "before --since"}),
    event(f"{BUSY}-3", 100, "2026-11-21T00:00:00Z", "comment.created", OTHER, {"body": "not Sami's"}),
    event(f"{BUSY}-3", 120, "2026-11-21T01:00:00Z", "artifact.approved", SAMI, {"reason": "not a type it keeps"}),
]
# How many events each issue updated since SINCE has: BUSY-3 two pages, BUSY-255 exactly one full page, LAST-1 three.
EVENT_COUNTS = {f"{BUSY}-3": 230, f"{BUSY}-255": 200, f"{LAST}-1": 3}
TEXT = ("--- D1 2026-11-21T10:00 AHXV6-3 ask.answered\n"
        "ASK: Where does state live?\nPICKED: Postgres, git\nTEXT: both\n\n"
        "--- D2 2026-11-22T09:00 AHXV6-3 comment.created\n"
        "ON ASK: Is every page read?\nWhy is this on the second page?\n\n"
        "--- D3 2026-11-23T08:00 AHXV6-255 message.created\n"
        "An issue of 200 events.\n\n"
        "--- D4 2026-11-24T07:00 ZLAST-1 comment.edited\n"
        "ON QUOTE: a quoted line\nOn the second page of projects.\n\n")


def event_rows() -> dict[str, list[dict]]:
    named = {(e["issue_key"], e["seq"]): e for e in KEPT + LEFT_OUT}
    return {key: [named.get((key, seq)) or event(key, seq, "2026-11-20T12:00:00Z") for seq in range(1, n + 1)]
            for key, n in EVENT_COUNTS.items()}


class Response(io.BytesIO):
    """What urlopen returns: the body, with its headers."""

    def __init__(self, data: bytes, headers: dict[str, str]) -> None:
        super().__init__(data)
        self.headers = email.message.Message()
        for name, value in headers.items():
            self.headers[name] = value


class FakeDispatch:
    """urllib.request.urlopen for the fixture's Dispatch: it serves SERVED and records every request. Its lists can name
    a cut: CUT is the instant the first page of each read of the projects list and of a project's issues names in its
    Dispatch-As-Of header, where the fake then takes `as_of` as a route that names a cut declares it (None: it names
    none and takes no `as_of`, as production at 36267ca7); a test that sets it runs check against
    dispatch_v2_routes.cut_routes, which declares `as_of` there. BUSY's issues list can change while it is read: MOVES
    holds the reads (the first is 1) during which, once their first page is served, its last row and the first row of
    the next page swap places; DROPS the reads during which, then, the row at DROPPED_AT leaves the list; a later page
    sent with `as_of` leaves out of its rows what ABSENT, a Dispatch-As-Of-Absent header in production's form
    (dispatch_v2_routes.captured_absent), names, and sends that header, or, with REFUSE, is HTTP 400 with that body
    (production's error envelope); READS counts its reads, by their pages at offset 0."""

    DROPPED_AT = 1  # on the first page

    def __init__(self) -> None:
        self.projects, self.issues, self.events = project_rows(), copy.deepcopy(ISSUE_ROWS), event_rows()
        self.calls: list[Call] = []
        self.cut: str | None = None
        self.moves: Container[int] = ()
        self.drops: Container[int] = ()
        self.absent: str | None = None
        self.refuse: dict | None = None
        self.reads = 0

    def urlopen(self, request, data=None, timeout=None, **_):
        url, method = request.full_url, request.get_method()
        parts = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
        route, self.named = None, {}
        try:
            if f"{parts.scheme}://{parts.netloc}" != SERVER or request.get_header("Authorization") != f"Bearer {TOKEN}":
                raise Refused(401, {"code": "UNAUTHORIZED", "error": f"fake: {url} is not {SERVER} with its bearer"})
            route = self.route_of(method, url)
            if route not in SERVED:
                raise Refused(404, {"code": "NOT_FOUND", "error": f"fake: it serves no {method} {route}"})
            if extra := sorted(set(query) - SERVED[route] - ({"as_of"} if self.cut else set())):
                raise Refused(400, {"code": "QUERY_KEY_UNKNOWN",
                                    "error": f"fake: it does not serve the query key {', '.join(extra)} of {route}"})
            status, body = 200, self.answer(route, parts.path, query)
        except Refused as r:
            status, body = r.status, r.body
        self.calls.append(Call(method, parts.path, query, route, status))
        data = json.dumps(body).encode()
        if status != 200:
            raise urllib.error.HTTPError(url, status, "refused by the fake", email.message.Message(), io.BytesIO(data))
        return Response(data, self.named)

    @staticmethod
    def route_of(method: str, url: str) -> str:
        """The route template of routes.json that serves the call (dispatch_v2_routes.check). Where check refuses it,
        production's answer: 400 QUERY_KEY_UNKNOWN for a query key its route does not declare, else 404."""
        try:
            return dispatch_v2_routes.check(method, url)["path"]
        except dispatch_v2_routes.QueryKeyUnknown as e:
            raise Refused(400, key_unknown(e.route, e.keys[0])) from e
        except AssertionError as e:
            raise Refused(404, {"code": "NOT_FOUND", "error": str(e)}) from e

    def answer(self, route: str, path: str, query: dict) -> dict:
        if route not in (PROJECTS, ISSUES):
            return self.events_page(route, path, query)
        if route == PROJECTS:
            rows = self.projects
        else:
            rows = self.issues.get(query["project"], []) if "project" in query else sum(self.issues.values(), [])
        got = page(route, rows, query)
        if got["offset"] == 0 and self.cut:
            self.named["Dispatch-As-Of"] = self.cut
        if route != ISSUES or query.get("project") != BUSY:
            return got
        at_cut = got["offset"] > 0 and "as_of" in query
        if at_cut and self.refuse:
            raise Refused(400, self.refuse)
        if at_cut and self.absent:
            got["items"] = left_out(got["items"], self.absent)
            self.named["Dispatch-As-Of-Absent"] = self.absent
        if got["offset"] == 0:
            self.reads += 1
            if self.reads in self.moves:  # ROWS is BUSY's own list
                n = got["limit"]
                rows[n - 1], rows[n] = rows[n], rows[n - 1]
            if self.reads in self.drops:
                del rows[self.DROPPED_AT]
        return got

    def events_page(self, route: str, path: str, query: dict) -> dict:
        try:
            after = int(query.get("after", 0))
        except ValueError as e:
            raise Refused(400, {"code": "QUERY_INVALID", "error": f"fake: after is an integer ({e})"}) from e
        key = urllib.parse.unquote(path.split("/")[4])
        return page(route, [e for e in self.events.get(key, []) if e["seq"] > after], query)


@dataclass
class Run:
    fake: FakeDispatch
    raised: BaseException | None  # what main() raised: asserted after the calls, so a wrong call is named first
    printed: str
    rows: list[dict] | None  # the --out file's rows; None when main() wrote none
    text: str | None  # the --text file; None when main() wrote none


RECORDED: dict[str, list[Call]] = {}  # the calls of each read of this module, for the inventory test


def run_main(name: str = "main", fake: FakeDispatch | None = None) -> Run:
    """main() with --since, --out and --text in a temporary directory, against FAKE (a new FakeDispatch by default);
    its calls are recorded as the read NAME."""
    fake, printed, raised = fake or FakeDispatch(), io.StringIO(), None
    with tempfile.TemporaryDirectory() as tmp:
        out, text = Path(tmp) / "human.jsonl", Path(tmp) / "human.txt"
        argv = [str(SCRIPT), "--since", SINCE, "--out", str(out), "--text", str(text)]
        env = {"HOME": tmp, "PATH": os.environ.get("PATH", ""), "DISPATCH_URL": SERVER, "DISPATCH_TOKEN": TOKEN}
        with mock.patch.object(reflect.urllib.request, "urlopen", fake.urlopen), \
                mock.patch.dict(os.environ, env, clear=True), mock.patch.object(sys, "argv", argv), \
                contextlib.redirect_stdout(printed):
            try:
                reflect.main()
            except (Exception, SystemExit) as e:
                raised = e
        rows = [json.loads(line) for line in out.read_text().splitlines()] if out.exists() else None
        written = text.read_text() if text.exists() else None
    RECORDED[name] = fake.calls
    return Run(fake, raised, printed.getvalue(), rows, written)


class ReadsOnV2(unittest.TestCase):
    def test_it_reads_every_project_issue_and_event_on_v2(self) -> None:
        run = run_main()
        calls = [(c.path, c.query, c.status) for c in run.fake.calls]
        # The projects in two pages at the route's largest limit, then each project's issues in the projects' order,
        # BUSY's in two pages: all before any event is read.
        lists = [(PROJECTS, {"limit": "200", "offset": "0"}, 200), (PROJECTS, {"limit": "200", "offset": "200"}, 200)]
        for project in project_rows():
            lists += [(ISSUES, {"project": project["key"], "limit": "250", "offset": str(offset)}, 200)
                      for offset in ((0, 250) if project["key"] == BUSY else (0,))]
        self.assertEqual(calls[:len(lists)], lists)
        # Then the events of each issue updated since SINCE, the issues read in parallel and each one's pages in
        # order. BUSY-255's one full page holds all of its total, so no page after it is read.
        events: dict[str, list] = {}
        for path, query, status in calls[len(lists):]:
            events.setdefault(path, []).append((query, status))
        self.assertEqual(events, {
            f"/api/v2/issues/{BUSY}-3/events": [({"limit": "200", "after": "0"}, 200),
                                                ({"limit": "200", "after": "200"}, 200)],
            f"/api/v2/issues/{BUSY}-255/events": [({"limit": "200", "after": "0"}, 200)],
            f"/api/v2/issues/{LAST}-1/events": [({"limit": "200", "after": "0"}, 200)],
        })
        self.assertIsNone(run.raised)
        self.assertEqual(run.rows, KEPT)
        self.assertEqual(run.text, TEXT)
        self.assertEqual(run.printed, f"3 issues updated since {SINCE}; 433 events; 4 kept\n")

    def test_every_extract_call_was_recorded(self) -> None:
        """Each extract-dispatch-human row of calls.json was called and served by a read of this module, matched by
        its method, the route template that check names and its exact set of query keys, and no call of those reads
        matches no row. The read is made here first when its test did not run (a run with -k), so a run that called
        nothing cannot pass."""
        rows = [r for r in dispatch_v2_routes.calls() if r["program"] == PROGRAM]
        self.assertTrue(rows, f"{dispatch_v2_routes.CALLS} holds no {PROGRAM} row")
        if "main" not in RECORDED:
            run_main()
        missing, outside = inventory_gaps(rows, RECORDED)
        self.assertEqual(missing, [])
        self.assertEqual(outside, [])

    def test_the_fake_refuses_what_production_refuses(self) -> None:
        """The fake's own control: production's 400 for a query key its route does not declare, 400 for a limit above
        the route's largest, and 404 for a path production does not serve."""
        fake = FakeDispatch()

        def get(path: str) -> tuple[int, dict]:
            req = urllib.request.Request(f"{SERVER}{path}", headers={"Authorization": f"Bearer {TOKEN}"})
            try:
                return 200, json.loads(fake.urlopen(req).read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())

        production = json.loads((dispatch_v2_routes.DATA / "query-key-unknown.json").read_text())
        self.assertEqual(get("/api/v2/issues?updated_since=2026-11-30T00:00:00Z"), (400, production))
        self.assertEqual(get("/api/v2/projects?limit=201")[0], 400)
        self.assertEqual(get(f"/api/v2/issues/{BUSY}-3/artifacts/spec-md/text")[0], 404)
        self.assertEqual([(c.route, c.status) for c in fake.calls], [(None, 400), (PROJECTS, 400), (None, 404)])


CUT = "2026-12-01T05:06:07.123456+00:00"  # an instant with a `+`, which the query must carry as a `+`
EVERY = range(1, 100)  # the read numbers of a list that changes on every read
E3 = next(r for r in dispatch_v2_routes.calls() if r["id"] == "E3")  # the issues list issues() reads, and its uses
E2 = next(r for r in dispatch_v2_routes.calls() if r["id"] == "E2")  # the projects list projects() reads, and its uses


class LeftOutDispatch(FakeDispatch):
    """FakeDispatch whose later page of the projects list or of an issues list, sent with `as_of`, is answered at that
    cut: each row without every member outside the `uses` of its list's row of calls.json (E2, E3), each named in
    Dispatch-As-Of-Absent in production's form (`/items/*/<member>`). LEFT holds the members it left out."""

    USES = {PROJECTS: E2["uses"], ISSUES: E3["uses"]}

    def __init__(self) -> None:
        super().__init__()
        self.left: set[str] = set()

    def answer(self, route: str, path: str, query: dict) -> dict:
        got = super().answer(route, path, query)
        if route not in self.USES or got["offset"] == 0 or "as_of" not in query:
            return got
        if unused := sorted({m for r in got["items"] for m in r} - set(self.USES[route])):
            header = absent_header(*unused)
            got["items"] = left_out(got["items"], header)
            self.named["Dispatch-As-Of-Absent"] = header
            self.left.update(unused)
        return got


class WholeLists(unittest.TestCase):
    """list_rows reads a whole list at one cut (dispatch://INFRA-4077/spec, R1; check c-dotfiles-whole-lists), here
    BUSY's issues in three pages at the route's largest limit, as issues() reads them (E3), against a fake that can
    change the list during a read (MOVES, DROPS), name an instant in Dispatch-As-Of (CUT), and answer a later page at
    that cut without the members a Dispatch-As-Of-Absent header in production's form names (ABSENT) or with a refusal
    (REFUSE). issues() passes list_rows the members it uses, which calls.json names as E3's `uses`."""

    def fake(self, moves: Container[int] = (), drops: Container[int] = (), cut: str | None = None,
             absent: str | None = None, refuse: dict | None = None) -> FakeDispatch:
        fake = FakeDispatch()
        largest = BOUNDS[ISSUES][1]
        fake.issues[BUSY] += [issue(f"{BUSY}-{n}", "2026-11-01T00:00:00.5Z") for n in range(261, 2 * largest + 11)]
        fake.moves, fake.drops, fake.cut, fake.absent, fake.refuse = moves, drops, cut, absent, refuse
        return fake

    def read(self, fake: FakeDispatch) -> list[dict]:
        """The rows list_rows returns issues() for BUSY's issues."""
        lists, list_rows = [], reflect.list_rows

        def recording(*args, **kwargs):
            lists.append(list_rows(*args, **kwargs))
            return lists[-1]

        table = dispatch_v2_routes.cut_routes() if fake.cut else dispatch_v2_routes.routes()
        with (mock.patch.object(reflect.urllib.request, "urlopen", fake.urlopen),
              mock.patch.object(reflect, "BASE_URL", f"{SERVER}/api/v2"), mock.patch.object(reflect, "TOKEN", TOKEN),
              mock.patch.object(reflect, "list_rows", recording),
              mock.patch.object(dispatch_v2_routes, "routes", lambda: table)):
            reflect.issues(BUSY, SINCE)
        self.assertEqual(len(lists), 1)
        return lists[0]

    def test_list_rows_a_row_moved_in_the_first_read_only_is_read_once_after_a_second_read(self) -> None:
        fake = self.fake(moves=(1,))
        keys = sorted(r["key"] for r in fake.issues[BUSY])
        self.assertEqual(sorted(r["key"] for r in self.read(fake)), keys)
        self.assertEqual(fake.reads, 2)

    def test_list_rows_a_row_moved_on_every_read_fails_after_three_reads(self) -> None:
        fake = self.fake(moves=EVERY)
        total = len(fake.issues[BUSY])
        with self.assertRaises(RuntimeError) as e:
            self.read(fake)
        self.assertEqual(fake.reads, 3)
        failed = f"GET /issues: none of 3 reads held each row once: total {total}, {total - 1} distinct keys"
        self.assertEqual(str(e.exception), failed)
        # The script fails as a failed read of Dispatch fails: main() raises, and writes neither --out nor --text.
        run = run_main("a list that moves on every read", self.fake(moves=EVERY))
        self.assertIsInstance(run.raised, RuntimeError)
        self.assertEqual((str(run.raised), run.fake.reads, run.rows, run.text), (failed, 3, None, None))

    def test_list_rows_the_cut_of_the_first_page_is_sent_on_every_later_page(self) -> None:
        for cut, sent in ((CUT, [None, CUT, CUT]), (None, [None, None, None])):
            fake = self.fake(cut=cut)
            keys = sorted(r["key"] for r in fake.issues[BUSY])
            self.assertEqual(sorted(r["key"] for r in self.read(fake)), keys)
            pages = [c.query for c in fake.calls if c.route == ISSUES]
            self.assertEqual([q.get("as_of") for q in pages], sent)
            self.assertEqual([c.status for c in fake.calls], [200, 200, 200])

    def test_list_rows_a_row_that_leaves_before_the_readers_place_is_read_again(self) -> None:
        # No key repeats in the first read, and the rows it keeps (the dropped row, not the row that moved up onto the
        # first page) equal the last page's `total`: only that `total`, one less than the first page's, shows it.
        fake = self.fake(drops=(1,))
        keys = [r["key"] for r in fake.issues[BUSY]]
        del keys[fake.DROPPED_AT]
        self.assertEqual(sorted(r["key"] for r in self.read(fake)), sorted(keys))
        self.assertEqual(fake.reads, 2)

    def test_list_rows_a_cut_that_leaves_out_a_member_or_is_refused_is_read_again_at_the_present(self) -> None:
        used = "updated_at"
        self.assertIn(used, E3["uses"])
        for fault, status in (("absent", 200), ("AS_OF_NOT_SERVED", 400), ("INVALID_AS_OF", 400),
                              ("QUERY_KEY_UNKNOWN", 400)):
            with self.subTest(fault=fault):
                # /items/*/updated_at, in production's form; QUERY_KEY_UNKNOWN names `as_of`, as a pod of the release
                # before, which does not declare it, refuses it.
                absent, refuse = (absent_header(used), None) if fault == "absent" else (None, cut_refusal(fault))
                fake = self.fake(cut=CUT, absent=absent, refuse=refuse)
                rows = copy.deepcopy(fake.issues[BUSY])
                self.assertEqual(sorted(self.read(fake), key=lambda r: r["key"]), sorted(rows, key=lambda r: r["key"]))
                self.assertEqual(fake.reads, 2)
                # The first read's second page, at the cut; then the whole list again at the present.
                pages = [(c.query.get("as_of"), c.status) for c in fake.calls if c.route == ISSUES]
                self.assertEqual(pages, [(None, 200), (CUT, status), (None, 200), (None, 200), (None, 200)])

    def test_list_rows_a_query_key_unknown_naming_another_key_fails_the_read(self) -> None:
        self.assertEqual(REFUSAL["key"], "updated_since")  # production's answer as it is: not the cut's `as_of`
        fake = self.fake(cut=CUT, refuse=REFUSAL)
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.read(fake)
        self.assertEqual(e.exception.code, 400)
        self.assertEqual(fake.reads, 1)  # not read again
        pages = [(c.query.get("as_of"), c.status) for c in fake.calls if c.route == ISSUES]
        self.assertEqual(pages, [(None, 200), (CUT, 400)])

    def test_list_rows_a_cut_that_leaves_out_only_unused_members_is_kept(self) -> None:
        absent = captured_absent()  # production's: /items/*/components/ids,/items/*/components/unknown
        self.assertEqual(absent, "/items/*/components/ids,/items/*/components/unknown")
        self.assertNotIn("components", E3["uses"])
        fake = self.fake(cut=CUT, absent=absent)
        for r in fake.issues[BUSY]:
            r["components"] = {"ids": [f"component-{r['key']}"], "unknown": []}
        rows = copy.deepcopy(fake.issues[BUSY])
        got = self.read(fake)
        self.assertEqual(fake.reads, 1)
        pages = [(c.query.get("as_of"), c.status) for c in fake.calls if c.route == ISSUES]
        self.assertEqual(pages, [(None, 200), (CUT, 200), (CUT, 200)])
        # Every row once, in the list's order; the later pages' rows, kept at the cut, lack only the components'
        # members, which issues() does not use.
        limit = BOUNDS[ISSUES][1]
        self.assertEqual(got[:limit], rows[:limit])
        self.assertEqual(got[limit:], [{**r, "components": {}} for r in rows[limit:]])

    def test_every_list_read_by_offset_sends_the_cut(self) -> None:
        """ReadsOnV2's run of main() again, against a fake whose projects and issues lists name an instant on each first
        page (CUT), with `as_of` declared on each route that a row of calls.json reads at one cut (cut_routes): each
        `at_cut` row of the script, E2 and E3, is recorded with a first page and a later page, each later page sends
        its read's instant, and each call of list_rows passes the `uses` of its row."""
        rows = [r for r in dispatch_v2_routes.calls() if r["program"] == PROGRAM and r.get("at_cut")]
        self.assertEqual([r["id"] for r in rows], ["E2", "E3"])
        fake, table, passed, list_rows = FakeDispatch(), dispatch_v2_routes.cut_routes(), [], reflect.list_rows
        fake.cut = CUT

        def recording(path, query, limit, *rest, **kwargs):
            passed.append((path, rest[0] if rest else kwargs.get("uses")))
            return list_rows(path, query, limit, *rest, **kwargs)

        with (mock.patch.object(dispatch_v2_routes, "routes", lambda: table),
              mock.patch.object(reflect, "list_rows", recording)):
            run = run_main("at a cut", fake)
        self.assertIsNone(run.raised)
        self.assertEqual(run.rows, KEPT)
        for row in rows:
            pages = [c for c in fake.calls if c.signature in signatures(row)]
            self.assertEqual({c.signature for c in pages if c.query.get("offset") == "0"}, {signature(row)})
            later = [(c.path, c.query.get("as_of"), c.status) for c in pages if c.query.get("offset") != "0"]
            self.assertTrue(later, (row["id"], [c.query for c in pages]))
            self.assertEqual(later, [(path, CUT, 200) for path, *_ in later])
        want = {r["path"].removeprefix("/api/v2"): r["uses"] for r in rows}
        self.assertEqual({path for path, _ in passed}, set(want))
        self.assertEqual([(path, uses) for path, uses in passed if uses is None or sorted(uses) != want[path]], [])

    def test_a_cut_that_leaves_out_every_unused_member_changes_no_output(self) -> None:
        """E2's and E3's `uses` hold every member the script reads. main() runs twice over ReadsOnV2's fixture (LAST
        alone on the second page of projects, BUSY-255 on the second page of BUSY's issues, each with events the script
        keeps): against the whole lists, and against LeftOutDispatch, which names an instant on each first page (CUT)
        and leaves out of each later page at it every member outside its list's `uses`. The script reads each list
        once, at the cut, and writes and prints the same: a member it reads that its set leaves out changes what it
        writes or fails its run."""
        whole, fake, table = run_main("whole rows"), LeftOutDispatch(), dispatch_v2_routes.cut_routes()
        fake.cut = CUT
        with mock.patch.object(dispatch_v2_routes, "routes", lambda: table):
            cut = run_main("at a cut without the unused members", fake)
        self.assertEqual((whole.raised, cut.raised), (None, None))
        # What the cut left out: a project's name, and each member of an issue row but its key and time.
        self.assertEqual(sorted(fake.left), ["assignee", "claim", "labels", "name", "parent", "resolved_priority",
                                             "status", "title"])
        lists = [c for c in fake.calls if c.route in (PROJECTS, ISSUES)]
        firsts = [(c.path, c.query.get("project")) for c in lists if c.query.get("offset") == "0"]
        self.assertEqual(len(firsts), len(set(firsts)), "a list read again")
        later = {(c.path, c.query.get("project"), c.query.get("as_of"), c.status) for c in lists
                 if c.query.get("offset") != "0"}
        self.assertEqual(later, {(PROJECTS, None, CUT, 200), (ISSUES, BUSY, CUT, 200)})
        self.assertEqual((cut.rows, cut.text, cut.printed), (whole.rows, whole.text, whole.printed))


if __name__ == "__main__":
    unittest.main()
