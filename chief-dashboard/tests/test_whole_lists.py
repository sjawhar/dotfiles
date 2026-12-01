"""Each whole-list read by offset is read at one cut (dispatch://INFRA-4077/spec, R1; check c-dotfiles-whole-lists).

`sources.read_pages` is read through `Dispatch.rows` and through dispatch-check's `_list`, with a fake
urllib.request.urlopen for one list that can change during a read: a row moves forward across a page boundary, or a
row the reader passed leaves the list. Its first answer of a read can name an instant in `Dispatch-As-Of`, and its
later answers at that cut can leave out members, which `Dispatch-As-Of-Absent` names by JSON pointers in production's
form (scripts/tests/dispatch_v2_routes.captured_absent: `*` in the row's place), or refuse the `as_of` (HTTP 400
AS_OF_NOT_SERVED or INVALID_AS_OF, or QUERY_KEY_UNKNOWN naming `as_of`, as a pod of the release before answers during a
rolling release; dispatch_v2_routes.cut_refusal). The members a reader's caller uses are the `uses` of its row of
scripts/tests/dispatch_v2/calls.json. Each test reads through the transport that f3c7cdae also uses and reads no name
that f3c7cdae lacks, so there its tests of the moved rows fail on an assertion."""

from __future__ import annotations

import contextlib
import email.message
import io
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Container
from pathlib import Path

import pytest
from test_dispatch_v2 import LISTS, NOW, SAMI, SERVER, TOKEN, FakeDispatch, Response, build, dispatch_v2_routes, iso

from chief_dashboard import dispatch_check as dc
from chief_dashboard import sources

ROUTE_DATA = Path(__file__).resolve().parents[2] / "scripts" / "tests" / "dispatch_v2"
CALLS = {r["id"]: r for r in json.loads((ROUTE_DATA / "calls.json").read_text())["calls"]}
REFUSAL = json.loads((ROUTE_DATA / "query-key-unknown.json").read_text())  # production's 400 envelope
PATH = "/api/v2/projects"
LIMIT = sources.LIST_LIMIT
N = 2 * LIMIT + 5  # three pages at the route's largest limit
KEYS = [f"P{i:03}" for i in range(N)]
DROPPED = KEYS[1]  # the row that leaves, from the first page
ISSUES = "/api/v2/issues"
ISSUE_LIMIT = sources.MAX_LIMIT["issues"]
CUT = "2026-12-01T05:06:07.123456+00:00"  # a `+` that the query must carry as a `+`
BLOCKS = json.loads((Path(__file__).parent / "data" / "dispatch_v2" / "references-blocks.json").read_text())
TARGET = BLOCKS["node"]["ref"]  # dispatch://INFRA-4077/spec
EVERY = range(1, 100)  # the read numbers of a list that changes on every read

# Each reader of a whole list: how it reads the list at a path under /api/v2, the start of its failure for the projects
# list, and its issue list: that list's row of calls.json, the query of its read, and a member its caller uses.
READERS = {
    "Dispatch.rows": (lambda api, path, **kw: api.rows(f"{sources.V2}/{path}", **kw), "GET /api/v2/projects: ",
                      ("S3", {"label": "stream", "open": "true"}, "title")),
    "dispatch_check._list": (lambda api, path, **kw: dc._list(api, path, **kw), "GET projects: ",
                             ("D1", {"project": "BET"}, "status")),
}


def read(reader: str, api: sources.Dispatch, path: str = "projects", **kw) -> list[dict]:
    """The list at PATH under /api/v2 (the projects list by default), read whole by READER."""
    return READERS[reader][0](api, path, **kw)


def issue_rows() -> list[dict]:
    """An issue list of three pages at its route's largest limit: lists.json's issue row, each with a key of its own and
    an issue's components, which production leaves out at a cut most often (`captured_absent`)."""
    return [{**LISTS["issues"]["items"][0], "key": f"BET-{n}", "components": {"ids": [f"component-{n}"], "unknown": []}}
            for n in range(1, 2 * ISSUE_LIMIT + 6)]


class MovingList:
    """urllib.request.urlopen for the list at PATH of ROWS (by default the projects list of N rows), read by limit and
    offset. Once the first page of a read is served, on each read whose number (the first is 1) is in MOVES, the last
    row of that page and the first row of the next swap places: the next page holds again a row the reader has, and
    the row it displaced is on no page the read reads. On each read in DROPS, DROPPED leaves the list then: the rows
    after it move up one, and the later pages' `total` is one less. CUT, when set, is the `Dispatch-As-Of` header of
    the first answer of each read. A later page sent with `as_of` leaves out of its rows what ABSENT, a
    `Dispatch-As-Of-Absent` header in production's form, names, and sends that header, or, with REFUSE, is HTTP 400
    with that body (production's error envelope). It records the query of each request."""

    def __init__(self, moves: Container[int] = (1,), drops: Container[int] = (), cut: str | None = None,
                 absent: str | None = None, refuse: dict | None = None, path: str = PATH,
                 rows: list[dict] | None = None) -> None:
        self.rows = rows if rows is not None else [
            {"key": key, "name": f"project {key}", "created_at": f"2026-11-{1 + n % 28:02}T00:00:00Z"}
            for n, key in enumerate(KEYS)]
        self.moves, self.drops, self.cut, self.absent, self.refuse = moves, drops, cut, absent, refuse
        self.path = path
        self.queries: list[dict] = []

    @property
    def reads(self) -> int:
        return sum(q["offset"] == "0" for q in self.queries)

    def urlopen(self, request, data=None, timeout=None, **_):
        parts = urllib.parse.urlsplit(request.full_url)
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == SERVER + self.path, request.full_url
        assert request.get_header("Authorization") == f"Bearer {TOKEN}"
        query = dict(urllib.parse.parse_qsl(parts.query))
        self.queries.append(query)
        limit, offset = int(query["limit"]), int(query["offset"])
        at_cut = offset > 0 and "as_of" in query
        if at_cut and self.refuse:
            raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", email.message.Message(),
                                         io.BytesIO(json.dumps(self.refuse).encode()))
        items = self.rows[offset:offset + limit]
        absent = self.absent if at_cut else None
        if absent:
            items = dispatch_v2_routes.left_out(items, absent)
        body = {"items": items, "total": len(self.rows), "limit": limit, "offset": offset}
        answer = Response(request.full_url, 200, json.dumps(body).encode(), "application/json")
        if absent:
            answer.headers["Dispatch-As-Of-Absent"] = absent
        if offset == 0:
            if self.cut:
                answer.headers["Dispatch-As-Of"] = self.cut
            if self.reads in self.moves:
                self.rows[limit - 1], self.rows[limit] = self.rows[limit], self.rows[limit - 1]
            if self.reads in self.drops:
                self.rows = [r for r in self.rows if r["key"] != DROPPED]
        return answer


class MovingIssues(FakeDispatch):
    """test_dispatch_v2's fake, whose issues list of a project (dispatch-check's D1) changes on every read: once the
    first page of a read is served, the last row of that page and the first row of the next swap places. READS counts
    the reads of that list."""

    reads = 0

    def issues(self, p, q, body):
        answer = super().issues(p, q, body)
        if "project" in q and q.get("offset") == "0":
            self.reads += 1
            keys = [k for k in self.w.issues if k.rsplit("-", 1)[0] == q["project"]]
            order = list(self.w.issues)
            n = int(q["limit"])
            i, j = order.index(keys[n - 1]), order.index(keys[n])
            order[i], order[j] = order[j], order[i]
            self.w.issues = {k: self.w.issues[k] for k in order}
        return answer


class HeldPages:
    """urllib.request.urlopen for the projects list of a first page and eight later pages. It holds each later page
    until a second later page is in flight (a threading.Barrier of two, 5 s at most), so a reader that reads page after
    page breaks the barrier, and it answers a lower offset later. It records the offsets whose wait broke and the most
    requests in flight at once."""

    def __init__(self) -> None:
        self.rows = [{"key": f"P{i:04}"} for i in range(8 * LIMIT + 1)]
        self.barrier, self.lock = threading.Barrier(2, timeout=5), threading.Lock()
        self.flying = self.most = 0
        self.broken: list[int] = []

    def urlopen(self, request, data=None, timeout=None, **_):
        parts = urllib.parse.urlsplit(request.full_url)
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == SERVER + PATH, request.full_url
        query = dict(urllib.parse.parse_qsl(parts.query))
        limit, offset = int(query["limit"]), int(query["offset"])
        with self.lock:
            self.flying += 1
            self.most = max(self.most, self.flying)
        try:
            if offset:
                try:
                    self.barrier.wait()
                except threading.BrokenBarrierError:
                    with self.lock:
                        self.broken.append(offset)
                time.sleep(0.01 * (10 - offset // limit))  # a lower offset comes back later
            body = {"items": self.rows[offset:offset + limit], "total": len(self.rows), "limit": limit,
                    "offset": offset}
            return Response(request.full_url, 200, json.dumps(body).encode(), "application/json")
        finally:
            with self.lock:
                self.flying -= 1


class References:
    """urllib.request.urlopen for the references to TARGET: ROWS, in references-blocks.json's envelope."""

    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.queries: list[dict] = []

    def urlopen(self, request, data=None, timeout=None, **_):
        parts = urllib.parse.urlsplit(request.full_url)
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == f"{SERVER}/api/v2/references", request.full_url
        query = dict(urllib.parse.parse_qsl(parts.query))
        self.queries.append(query)
        limit, offset = int(query["limit"]), int(query["offset"])
        body = {"node": BLOCKS["node"], "items": self.rows[offset:offset + limit], "total": len(self.rows),
                "limit": limit, "offset": offset}
        return Response(request.full_url, 200, json.dumps(body).encode(), "application/json")


@pytest.fixture
def install(tmp_path, monkeypatch):
    config = tmp_path / "envoy.json"
    config.write_text(json.dumps({"dispatch": {"enabled": True, "serverUrl": SERVER, "token": TOKEN}}))
    monkeypatch.setattr(sources, "ENVOY_CONFIG", config)

    def install(fake) -> sources.Dispatch:
        monkeypatch.setattr(urllib.request, "urlopen", fake.urlopen)
        return sources.Dispatch()
    return install


@pytest.mark.parametrize("reader", READERS)
def test_read_pages_a_row_moved_in_the_first_read_only_is_read_once_after_a_second_read(reader, install):
    fake = MovingList()
    got = read(reader, install(fake))
    assert sorted(row["key"] for row in got) == KEYS
    assert fake.reads == 2


@pytest.mark.parametrize("reader", READERS)
def test_read_pages_a_row_moved_on_every_read_fails_after_three_reads(reader, install, monkeypatch):
    fake = MovingList(moves=EVERY)
    with pytest.raises(sources.SourceError) as e:
        read(reader, install(fake))
    assert fake.reads == 3
    assert str(e.value).startswith(READERS[reader][1]), e.value
    assert f"total {N}, {N - 1} distinct keys" in str(e.value), e.value
    if reader != "dispatch_check._list":
        return
    # The program that reads through `_list` fails as a failed read of Dispatch fails: dispatch-check's run over a
    # Dispatch whose issues list (D1) moves on every read prints the project's summary as NOT READ and exits 1.
    world = MovingIssues(build())
    total = sum(key.startswith("BET-") for key in world.w.issues)
    monkeypatch.setattr(urllib.request, "urlopen", world.urlopen)
    monkeypatch.setattr(dc, "OPERATOR", SAMI)
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = dc.main(["--project", "BET", "--as-of", iso(NOW), "--no-redrive"], api=sources.Dispatch(),
                       github=lambda keys, linked: {})
    assert (code, world.reads, err.getvalue()) == (1, 3, "")
    assert out.getvalue().splitlines() == [
        f"DISPATCH-SUMMARY BET: NOT READ (SourceError: GET issues: none of 3 reads held each row once: total {total}, "
        f"{total - 1} distinct keys)"]


@pytest.mark.parametrize("reader", READERS)
def test_read_pages_the_cut_of_the_first_page_is_sent_on_every_later_page(reader, install):
    named = MovingList(moves=(), cut=CUT)
    assert len(read(reader, install(named))) == N
    assert [q.get("as_of") for q in named.queries] == [None, CUT, CUT]
    none = MovingList(moves=())
    assert len(read(reader, install(none))) == N
    assert len(none.queries) == 3 and not any("as_of" in q for q in none.queries), none.queries


@pytest.mark.parametrize("reader", READERS)
def test_read_pages_a_row_that_leaves_before_the_readers_place_is_read_again(reader, install):
    # No key repeats in the first read, and the rows it keeps (DROPPED, not the row that moved up onto the first page)
    # equal the last page's `total`: only that `total`, one less than the first page's, shows the list changed.
    fake = MovingList(moves=(), drops=(1,))
    got = read(reader, install(fake))
    assert sorted(row["key"] for row in got) == [key for key in KEYS if key != DROPPED]
    assert fake.reads == 2


@pytest.mark.parametrize("fault", ["absent", "AS_OF_NOT_SERVED", "INVALID_AS_OF", "QUERY_KEY_UNKNOWN"])
@pytest.mark.parametrize("reader", READERS)
def test_read_pages_a_cut_that_leaves_out_a_member_or_is_refused_is_read_again_at_the_present(reader, fault, install):
    row, query, used = READERS[reader][2]
    uses = CALLS[row]["uses"]
    assert used in uses
    absent = dispatch_v2_routes.absent_header(used)  # /items/*/status on D1, in production's form
    # QUERY_KEY_UNKNOWN names `as_of`: a pod of the release before, which does not declare it, refuses it.
    fake = MovingList(moves=(), cut=CUT, absent=absent if fault == "absent" else None,
                      refuse=None if fault == "absent" else dispatch_v2_routes.cut_refusal(fault), path=ISSUES,
                      rows=issue_rows())
    got = read(reader, install(fake), "issues", uses=uses, **query)
    assert got == fake.rows  # every row once, in offset order, with every member
    assert fake.reads == 2
    second = max(n for n, q in enumerate(fake.queries) if q["offset"] == "0")
    assert "as_of" not in fake.queries[0]
    assert {q.get("as_of") for q in fake.queries[1:second]} == {CUT}  # the first read's later pages, at the cut
    assert [q.get("as_of") for q in fake.queries[second:]] == [None, None, None]


@pytest.mark.parametrize("reader", READERS)
def test_read_pages_a_query_key_unknown_naming_another_key_fails_the_read(reader, install):
    row, query, _ = READERS[reader][2]
    assert REFUSAL["key"] == "updated_since"  # production's answer as it is: not the cut's `as_of`
    fake = MovingList(moves=(), cut=CUT, refuse=REFUSAL, path=ISSUES, rows=issue_rows())
    with pytest.raises(sources.SourceError) as e:
        read(reader, install(fake), "issues", uses=CALLS[row]["uses"], **query)
    assert (e.value.status, e.value.code) == (400, "QUERY_KEY_UNKNOWN")
    assert "updated_since" in str(e.value)
    assert fake.reads == 1  # not read again
    assert {q.get("as_of") for q in fake.queries[1:]} == {CUT}


@pytest.mark.parametrize("reader", READERS)
def test_read_pages_a_cut_that_leaves_out_only_unused_members_is_kept(reader, install):
    row, query, _ = READERS[reader][2]
    uses = CALLS[row]["uses"]
    absent = dispatch_v2_routes.captured_absent()  # production's: /items/*/components/ids,/items/*/components/unknown
    assert absent == "/items/*/components/ids,/items/*/components/unknown" and "components" not in uses
    fake = MovingList(moves=(), cut=CUT, absent=absent, path=ISSUES, rows=issue_rows())
    got = read(reader, install(fake), "issues", uses=uses, **query)
    assert fake.reads == 1
    assert [q.get("as_of") for q in fake.queries] == [None, CUT, CUT]
    # Every row once, in offset order; the later pages' rows, kept at the cut, lack only the components' members.
    assert got[:ISSUE_LIMIT] == fake.rows[:ISSUE_LIMIT]
    assert got[ISSUE_LIMIT:] == [{**r, "components": {}} for r in fake.rows[ISSUE_LIMIT:]]


def test_read_pages_reads_the_later_pages_at_once_and_keeps_them_in_offset_order(install):
    """The later pages are read at the same time, four (IN_FLIGHT) at most, and a page that comes back first does not
    come first: the rows stay in offset order."""
    fake = HeldPages()
    got = install(fake).rows(PATH)
    assert fake.broken == []  # each later page was in flight with another
    assert [row["key"] for row in got] == [row["key"] for row in fake.rows]
    assert fake.most == 4


@pytest.mark.parametrize("reader", READERS)
def test_read_pages_keeps_each_reference_to_a_block_of_the_target_once(reader, install):
    """Production's references to INFRA-4077's spec (references-blocks.json): one node cites several blocks of the
    target in one event, so the target's block is part of a reference's key; and a copy of one row that differs only
    in its edge's `kind` is another row, so the kind is part of it too. One page holds every row."""
    items = BLOCKS["items"]
    assert len({(r["node"]["id"], r["source_seq"]) for r in items}) < len(items)  # without the block
    twin = {**items[0], "kind": next(r["kind"] for r in items if r["kind"] != items[0]["kind"])}
    assert twin not in items
    rows = [*items, twin]
    fake = References(rows)
    got = READERS[reader][0](install(fake), "references", to=TARGET)
    assert got == rows
    assert fake.queries == [{"to": TARGET, "limit": str(LIMIT), "offset": "0"}]
