"""Each whole-list read by offset is read at one cut (dispatch://INFRA-4077/spec, R1; check c-dotfiles-whole-lists).

`sources.read_pages` is read through `Dispatch.rows` and through dispatch-check's `_list`, with a fake
urllib.request.urlopen for one list that can change during a read: a row moves forward across a page boundary, or a
row the reader passed leaves the list. Its first answer of a read can name an instant in `Dispatch-As-Of`, and its
later answers at that cut can leave out a member (`Dispatch-As-Of-Absent`) or refuse the `as_of` (HTTP 400
AS_OF_NOT_SERVED)."""

from __future__ import annotations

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
from test_dispatch_v2 import SERVER, TOKEN, Response

from chief_dashboard import dispatch_check as dc
from chief_dashboard import sources

PATH = "/api/v2/projects"
LIMIT = sources.LIST_LIMIT
N = 2 * LIMIT + 5  # three pages at the route's largest limit
KEYS = [f"P{i:03}" for i in range(N)]
DROPPED = KEYS[1]  # the row that leaves, from the first page
CUT = "2026-12-01T05:06:07.123456+00:00"  # a `+` that the query must carry as a `+`
BLOCKS = json.loads((Path(__file__).parent / "data" / "dispatch_v2" / "references-blocks.json").read_text())
EVERY = range(1, 100)  # the read numbers of a list that changes on every read

# Each reader of a whole list, with the path its failure names.
READERS = {
    "Dispatch.rows": (lambda api: api.rows(PATH), "GET /api/v2/projects: "),
    "dispatch_check._list": (lambda api: dc._list(api, "projects"), "GET projects: "),
}


class MovingList:
    """urllib.request.urlopen for the projects list of N rows, read by limit and offset. Once the first page of a read
    is served, on each read whose number (the first is 1) is in MOVES, the last row of that page and the first row of
    the next swap places: the next page holds again a row the reader has, and the row it displaced is on no page the
    read reads. On each read in DROPS, DROPPED leaves the list then: the rows after it move up one, and the later
    pages' `total` is one less. CUT, when set, is the `Dispatch-As-Of` header of the first answer of each read. FAULT
    is how a later page sent with `as_of` is answered: "absent" leaves out each row's `name` and names it in
    `Dispatch-As-Of-Absent`, and "refused" is HTTP 400 AS_OF_NOT_SERVED. It records the query of each request."""

    def __init__(self, moves: Container[int] = (1,), drops: Container[int] = (), cut: str | None = None,
                 fault: str | None = None) -> None:
        self.rows = [{"key": key, "name": f"project {key}"} for key in KEYS]
        self.moves, self.drops, self.cut, self.fault = moves, drops, cut, fault
        self.queries: list[dict] = []

    @property
    def reads(self) -> int:
        return sum(q["offset"] == "0" for q in self.queries)

    def urlopen(self, request, data=None, timeout=None, **_):
        parts = urllib.parse.urlsplit(request.full_url)
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == SERVER + PATH, request.full_url
        assert request.get_header("Authorization") == f"Bearer {TOKEN}"
        query = dict(urllib.parse.parse_qsl(parts.query))
        self.queries.append(query)
        limit, offset = int(query["limit"]), int(query["offset"])
        at_cut = offset > 0 and "as_of" in query
        if at_cut and self.fault == "refused":
            refusal = json.dumps({"code": "AS_OF_NOT_SERVED", "error": "fake: this list answers no as_of"}).encode()
            raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", email.message.Message(),
                                         io.BytesIO(refusal))
        absent = at_cut and self.fault == "absent"
        items = [{"key": r["key"]} if absent else r for r in self.rows[offset:offset + limit]]
        body = {"items": items, "total": len(self.rows), "limit": limit, "offset": offset}
        answer = Response(request.full_url, 200, json.dumps(body).encode(), "application/json")
        if absent:
            answer.headers["Dispatch-As-Of-Absent"] = "name"
        if offset == 0:
            if self.cut:
                answer.headers["Dispatch-As-Of"] = self.cut
            if self.reads in self.moves:
                self.rows[LIMIT - 1], self.rows[LIMIT] = self.rows[LIMIT], self.rows[LIMIT - 1]
            if self.reads in self.drops:
                self.rows = [r for r in self.rows if r["key"] != DROPPED]
        return answer


@pytest.fixture
def install(tmp_path, monkeypatch):
    config = tmp_path / "envoy.json"
    config.write_text(json.dumps({"dispatch": {"enabled": True, "serverUrl": SERVER, "token": TOKEN}}))
    monkeypatch.setattr(sources, "ENVOY_CONFIG", config)

    def install(fake: MovingList) -> sources.Dispatch:
        monkeypatch.setattr(urllib.request, "urlopen", fake.urlopen)
        return sources.Dispatch()
    return install


@pytest.mark.parametrize("reader", READERS)
def test_read_pages_a_row_moved_in_the_first_read_only_is_read_once_after_a_second_read(reader, install):
    fake = MovingList()
    got = READERS[reader][0](install(fake))
    assert sorted(row["key"] for row in got) == KEYS
    assert fake.reads == 2


@pytest.mark.parametrize("reader", READERS)
def test_read_pages_a_row_moved_on_every_read_fails_after_three_reads(reader, install):
    fake = MovingList(moves=EVERY)
    read, named = READERS[reader]
    with pytest.raises(sources.SourceError) as e:
        read(install(fake))
    assert fake.reads == 3
    assert str(e.value).startswith(named), e.value
    assert f"total {N}, {N - 1} distinct keys" in str(e.value), e.value


@pytest.mark.parametrize("reader", READERS)
def test_read_pages_the_cut_of_the_first_page_is_sent_on_every_later_page(reader, install):
    read = READERS[reader][0]
    named = MovingList(moves=(), cut=CUT)
    assert len(read(install(named))) == N
    assert [q.get("as_of") for q in named.queries] == [None, CUT, CUT]
    none = MovingList(moves=())
    assert len(read(install(none))) == N
    assert len(none.queries) == 3 and not any("as_of" in q for q in none.queries), none.queries


@pytest.mark.parametrize("reader", READERS)
def test_read_pages_a_row_that_leaves_before_the_readers_place_is_read_again(reader, install):
    # No key repeats in the first read, and the rows it keeps (DROPPED, not the row that moved up onto the first page)
    # equal the last page's `total`: only that `total`, one less than the first page's, shows the list changed.
    fake = MovingList(moves=(), drops=(1,))
    got = READERS[reader][0](install(fake))
    assert sorted(row["key"] for row in got) == [key for key in KEYS if key != DROPPED]
    assert fake.reads == 2


@pytest.mark.parametrize("fault", ["absent", "refused"])
@pytest.mark.parametrize("reader", READERS)
def test_read_pages_a_cut_that_leaves_out_a_member_or_is_refused_is_read_again_at_the_present(reader, fault, install):
    fake = MovingList(moves=(), cut=CUT, fault=fault)
    got = READERS[reader][0](install(fake))
    assert sorted(row["key"] for row in got) == KEYS
    assert all(set(row) == {"key", "name"} for row in got)
    assert fake.reads == 2
    second = max(n for n, q in enumerate(fake.queries) if q["offset"] == "0")
    assert "as_of" not in fake.queries[0]
    assert {q.get("as_of") for q in fake.queries[1:second]} == {CUT}  # the first read's later pages, at the cut
    assert [q.get("as_of") for q in fake.queries[second:]] == [None, None, None]


def test_read_pages_reads_the_later_pages_at_once_and_keeps_them_in_offset_order():
    """The later pages are read at the same time, IN_FLIGHT at most, and a page that comes back first does not come
    first: the rows stay in offset order."""
    rows = [{"key": f"P{i:04}"} for i in range(8 * LIMIT + 1)]  # a first page and eight later pages
    lock, flying, most = threading.Lock(), [0], [0]

    def get_page(path: str, query: dict) -> dict:
        with lock:
            flying[0] += 1
            most[0] = max(most[0], flying[0])
        time.sleep(0.01 * (10 - query["offset"] // LIMIT) if query["offset"] else 0)  # a lower offset comes later
        with lock:
            flying[0] -= 1
        return {"items": rows[query["offset"]:query["offset"] + query["limit"]], "total": len(rows)}

    got = sources.read_pages(get_page, PATH, {})
    assert [row for row, _ in got] == rows
    assert most[0] == sources.IN_FLIGHT


def test_read_pages_keeps_each_reference_to_a_block_of_the_target_once():
    """Production's references to INFRA-4077's spec (references-blocks.json): one node cites several blocks of the
    target in one event, so the target's block is part of a reference's identity. One page holds every row."""
    assert len({(r["node"]["id"], r["source_seq"]) for r in BLOCKS["items"]}) < BLOCKS["total"]  # without the block
    queries: list[dict] = []

    def get_page(path: str, query: dict) -> dict:
        queries.append(query)
        return BLOCKS

    got = sources.read_pages(get_page, f"{sources.V2}/references", {"to": "dispatch://INFRA-4077/spec"})
    assert [row for row, _ in got] == BLOCKS["items"]
    assert len(got) == BLOCKS["total"]
    assert queries == [{"to": "dispatch://INFRA-4077/spec", "limit": LIMIT, "offset": 0}]
