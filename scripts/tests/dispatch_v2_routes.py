#!/usr/bin/env python3
"""The /api/v2 routes that production Dispatch serves, and the check that a call of a moved program is one of them
(dispatch://INFRA-4077).

dispatch_v2/routes.json holds each route of production's `GET /api/v2` index, sorted by path then method: its method,
its path template, and the names of its `in: query` parameters in packages/contracts/schemas/dispatch-openapi-v2.json
of cybermonklabs/legion at the commit that production's /healthz named. It names that commit and the time of the
read. The document's /api/v2/_test/* operations are not in it. dispatch_v2/calls.json holds each /api/v2 call of the
programs that moved (the route map of dispatch://INFRA-4077/artifact/plan-md): a row id, the program, the method, the
route template as routes.json names it, and the query keys that the call sends. A whole-list read by offset also holds
`at_cut`: the keys that only a later page of a read at one cut adds to them (`as_of`, the instant the first page's
`Dispatch-As-Of` header named), so a recorded call of the row sends its query keys plus any of its `at_cut` keys; and
`uses`: the members of the list's rows that the call's caller uses, which the program passes its reader, so that a
later page at the cut that leaves out only other members (`Dispatch-As-Of-Absent`) is kept.

check(method, url, body=None) returns the route of routes.json that serves a call. `url` is absolute or a path. A
{param} segment of a route matches any segment but an empty one, and where two routes match, the one with a literal
segment at the first segment where they differ wins, as in Go's ServeMux, which serves Dispatch. So a call of
/api/v2/asks/open is a call of `GET /api/v2/asks/{id}`. check raises AssertionError, which names the call (its body
too, when given), when no route has the method and path, and QueryKeyUnknown, an AssertionError that also holds the
route and the undeclared keys, when the call sends a query key that the route does not declare: Dispatch refuses such
a key with 400 QUERY_KEY_UNKNOWN. Query keys are compared by name. routes.json holds no request body schema, so check
does not judge a body.

It also holds what the fakes of the moved programs' tests share: BOUNDS, the default and the largest `limit` of each
list route they read; Call, a request a fake records; Refused, a fake's error answer; page, one page of a list in
production's envelope; key_unknown, production's QUERY_KEY_UNKNOWN answer; params_of; signature, a row of calls.json
as a recorded call's signature, and signatures, each signature a call of the row can have (its `at_cut` keys too);
inventory_gaps, which their inventory tests assert empty; cut_routes, routes.json with each `at_cut` key declared on
its row's route, the table of a fake whose lists answer at a cut; and what a later page at that cut answers:
captured_absent, the `Dispatch-As-Of-Absent` header production sent, absent_header, a header of that form for other
members, left_out, a page's rows without what such a header names, and cut_refusal, a refusal of its `as_of`.

As a program it has two commands. No test runs either against a network.

  dispatch_v2_routes.py capture [--commit SHA]
      Writes routes.json from production, with GET requests only and no credential, since both reads answer without
      one: $DISPATCH_URL/api/v2 for each route's method and path, and $DISPATCH_URL/healthz for the commit (unless
      --commit names it); then the OpenAPI document at that commit, packages/contracts/schemas/dispatch-openapi-v2.json,
      through `gh api`. It fails when a production route has no operation in the document.
  dispatch_v2_routes.py missing OPENAPI.json
      Prints each row of calls.json that the document does not serve (no operation for its method and path, or an
      operation that does not declare one of its query keys). Then, for each `at_cut` key of each row, `<id> <key>
      declared` or `<id> <key> not declared` (on the 18 whole-list reads by offset, `<id> as_of ...`), and once
      `agents after declared` or `agents after not declared`: whether GET /api/v2/agents declares `after`, which the
      agents reads by session id need (plan W7d). These lines record what the document serves and do not change the
      exit status: 1 when a row is not served, else 0.

The fixtures of this move are answers of production, read with GET only. A read that needs a credential runs inside
`dispatch proxy`, which adds this session's credential, so no command holds one (scripts/AGENTS.md); with $S a
directory from `mktemp -d`:

  dispatch proxy --socket "$S/s" -- bash -c '<the reads>'
  U=http://dispatch   # the proxy reads the path and the query, not the host

each URL below is read inside it with `curl -fsS --unix-socket "$DISPATCH_PROXY_SOCKET" "<URL>"`:

- scripts/tests/dispatch_v2/routes.json (`capture` makes these three reads, straight, with no credential):
  `curl -fsS "$DISPATCH_URL/api/v2"` for the method and path of each route; `curl -fsS "$DISPATCH_URL/healthz"` for
  `commit`; and, while that commit holds the file,
  gh api "repos/cybermonklabs/legion/contents/packages/contracts/schemas/dispatch-openapi-v2.json?ref=<commit>" \\
      -H "Accept: application/vnd.github.raw"
  for each operation's `in: query` parameter names. A commit that no longer holds the file gives the document that
  its server release (the legion-envoy-v* tag that names the commit) attaches, checked against that release's
  SHA256SUMS (dispatch://INFRA-4077/artifact/plan-md, "(D)").
- chief-dashboard/tests/data/dispatch_v2/lists.json, the projects, agents and issues lists (an envelope with `total`
  above `limit`): "$U/api/v2/projects?limit=2", "$U/api/v2/agents?limit=2", "$U/api/v2/issues?project=BET&limit=2".
- issue-bet-3.json, issue-bet-75-reach.json and issue-infra-49-reach.json in that directory, the issue item plain and
  with include=reach (on 2026-11-30 BET-75 had no route holder and INFRA-49 had one): "$U/api/v2/issues/BET-3",
  "$U/api/v2/issues/BET-75?include=reach", "$U/api/v2/issues/INFRA-49?include=reach".
- events-bet-3.json in that directory, the events envelope over the seq window that
  chief-dashboard/tests/data/dispatch_check/bet-3.json records (it keeps its recorded events, seq 105 to 114):
  "$U/api/v2/issues/BET-3/events?after=104&limit=2".
- versions-bet-83-explainer.json, versions-bet-74-plan.json and version-bet-74-plan.json:
  "$U/api/v2/artifacts/<id>/versions?limit=200", with each id from "$U/api/v2/issues/BET-83" and
  "$U/api/v2/issues/BET-74"; "$U/api/v2/artifacts/<plan id of BET-74>/versions/<n>" for the first version that holds
  a date.
- artifact-text.json and artifact-by-slug-text.json, a document's text by id and by slug:
  "$U/api/v2/artifacts/<spec id of BET-3>?include=text",
  "$U/api/v2/issues/BET-83/artifacts?slug=<a -script slug>&include=text".
- asks-infra.json and asks-ossv.json, for P in INFRA and OSSV: "$U/api/v2/asks?state=open&project=$P&limit=200" and
  "$U/api/v2/issues/<key>" for each ask's issue, read in the same minute as the id order of the same asks on the
  earlier API version. The command for that id order names a route of that version, so only the plan holds it.
- ask-thread.json, comment.json and message.json: "$U/api/v2/asks/<BET-3 recorded ask id>?include=thread",
  "$U/api/v2/comments/<a comment id of bet-3.json>", "$U/api/v2/messages/<a message id of messages-infra-460.json>".
- references.json: "$U/api/v2/references?to=<the BET-3 recorded reference>&limit=2".
- references-blocks.json, the references to a document where one node references several of its blocks, so a row's
  `block` is part of its identity: "$U/api/v2/references?to=dispatch://INFRA-4077/spec&limit=200", trimmed with
  jq '{node: (.node | {kind, id, ref})} + {items: [.items[] | {kind, direction, node: (.node | {kind, id, ref})}
  + (if has("block") then {block: (.block | if . then {kind, id, ref} else null end)} else {} end)
  + {created_at, source_seq}], total, limit, offset}'
- as-of-headers-v1-issues.txt in that directory, the `Dispatch-As-Of` and `Dispatch-As-Of-Absent` headers of
  production's answer to a page of an issue list read at a cut (2026-12-01): a capture of the earlier API version's
  issue list, as no /api/v2 list answered at a cut. Its pointers name `/issues/*`, that version's list member, where
  /api/v2 names `/items/*`. The command names a route of that version, so only the plan holds it.
- messages-infra-460.json: "$U/api/v2/issues/INFRA-460/messages?limit=2".
- query-key-unknown.json, the refusal of an undeclared query key (read with -sS, not -fsS, to keep the 400 answer):
  "$U/api/v2/issues?updated_since=2026-11-30T00:00:00Z".
- query-key-unknown-as-of.json and query-key-unknown-after.json, the same refusal naming `as_of` on a later page of
  an issue list and `after` on the agents list, as a pod of a release that does not declare the key answers it during
  a rolling release (read with -sS on 2026-12-01, production /healthz 36267ca7):
  "$U/api/v2/issues?project=INFRA&limit=2&offset=2&as_of=<an RFC 3339 time a few minutes before the run>",
  "$U/api/v2/agents?limit=2&offset=0&after=<a session id>".
- post-message.json, the 201 answer of the standup POST: not production, which takes no write from this move, but the
  local Dispatch stack of the same-result harness: POST /api/v2/issues/<KEY>/messages with the standup body.
- scripts/tests/dispatch_v2/sami-said.json: "$U/api/v2/issues?updated_from=<T>&limit=2",
  "$U/api/v2/issues/<key>/events?sort=-seq&limit=1".
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import functools
import itertools
import json
import os
import subprocess
import sys
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

DATA = Path(__file__).resolve().parent / "dispatch_v2"
ROUTES = DATA / "routes.json"
CALLS = DATA / "calls.json"
SHAPES = Path(__file__).resolve().parents[2] / "chief-dashboard" / "tests" / "data" / "dispatch_v2"
DOCUMENT = "packages/contracts/schemas/dispatch-openapi-v2.json"
TEST_ROUTES = "/api/v2/_test/"
OPERATIONS = ("get", "put", "post", "delete", "patch", "head", "options", "trace")
AGENTS = "/api/v2/agents"  # the list the agents reads (S6, D2) read by session id where its route declares `after`


@functools.cache
def routes() -> dict:
    """routes.json: {commit, read_at, routes: [{method, path, query}]}."""
    return json.loads(ROUTES.read_text())


@functools.cache
def calls() -> list[dict]:
    """The rows of calls.json: [{id, program, method, path, query, at_cut (where a later page sends a cut)}]."""
    return json.loads(CALLS.read_text())["calls"]


def _param(segment: str) -> bool:
    return segment.startswith("{") and segment.endswith("}")


def _route(table: list[dict], method: str, path: str) -> dict | None:
    """The route of `table` that serves `method` on `path`, or None. `path` may be a template too: its {param}
    segment then matches only a {param} segment of a route."""
    segments = [urllib.parse.unquote(s) for s in path.split("/")]
    best: tuple[list[bool], dict] | None = None
    for route in table:
        pattern = route["path"].split("/")
        if route["method"] != method or len(pattern) != len(segments):
            continue
        if all(bool(seg) if _param(pat) else seg == pat for pat, seg in zip(pattern, segments, strict=True)):
            rank = [_param(pat) for pat in pattern]
            if best is None or rank < best[0]:
                best = (rank, route)
    return best[1] if best else None


class QueryKeyUnknown(AssertionError):
    """check's refusal of a call that sends a query key its route does not declare: the route (a row of routes.json)
    and the undeclared keys, sorted."""

    def __init__(self, message: str, route: dict, keys: list[str]) -> None:
        super().__init__(message)
        self.route, self.keys = route, keys


def check(method: str, url: str, body=None) -> dict:
    """The route of routes.json that serves this call; AssertionError, naming the call, where none does
    (QueryKeyUnknown where the route does not declare a query key the call sends)."""
    table = routes()
    parts = urllib.parse.urlsplit(url)
    call = f"{method} {url}" + ("" if body is None else f" with body {body!r:.300}")
    route = _route(table["routes"], method, parts.path)
    if route is None:
        raise AssertionError(f"{call}: no route of routes.json (commit {table['commit'][:8]}) has this "
                             "method and path")
    keys = {k for k, _ in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)}
    if unknown := sorted(keys - set(route["query"])):
        raise QueryKeyUnknown(f"{call}: {route['method']} {route['path']} declares no query key {', '.join(unknown)} "
                              f"(it declares {', '.join(route['query']) or 'none'})", route, unknown)
    return route


# --- what the fakes of the moved programs' tests share ---

# The default and the largest `limit` of each list route the moved programs read, as production's GET /api/v2 names
# them (2026-11-30).
BOUNDS = {
    "/api/v2/projects": (50, 200),
    "/api/v2/agents": (50, 200),
    "/api/v2/issues": (50, 250),
    "/api/v2/asks": (50, 200),
    "/api/v2/references": (50, 200),
    "/api/v2/artifacts/{id}/versions": (50, 200),
    "/api/v2/issues/{key}/events": (200, 200),
    "/api/v2/issues/{key}/messages": (50, 200),
}


@dataclass
class Call:
    """One request of a fake's /api routes: its method, path and query, the route template of routes.json that serves
    it (None where none does), and the status the fake answered."""

    method: str
    path: str
    query: dict[str, str]
    route: str | None
    status: int

    @property
    def signature(self) -> tuple:
        return self.method, self.route, frozenset(self.query)


class Refused(Exception):
    """An error answer of a fake: its status and its body, in production's shape (code and error)."""

    def __init__(self, status: int, body: dict):
        super().__init__(body["error"])
        self.status, self.body = status, body


def signature(row: dict) -> tuple:
    """A row of calls.json as a recorded call's signature: its method, its route template, its query keys."""
    return row["method"], row["path"], frozenset(row["query"])


def signatures(row: dict) -> set[tuple]:
    """Each signature a recorded call of a row of calls.json can have: its query keys, plus any of its `at_cut` keys,
    which a later page of a read at one cut adds."""
    cut = row.get("at_cut", [])
    return {(row["method"], row["path"], frozenset(row["query"]) | frozenset(extra))
            for n in range(len(cut) + 1) for extra in itertools.combinations(cut, n)}


def params_of(route: str, path: str) -> dict[str, str]:
    """The value in PATH of each {param} segment of the route template ROUTE."""
    return {t[1:-1]: urllib.parse.unquote(s) for t, s in zip(route.split("/"), path.split("/"), strict=True)
            if t.startswith("{")}


def key_unknown(route: dict, key: str) -> dict:
    """Production's answer to a query key that ROUTE does not declare (dispatch_v2/query-key-unknown.json)."""
    return {"code": "QUERY_KEY_UNKNOWN",
            "error": f'this route does not declare the query key "{key}"; it declares {", ".join(route["query"])}',
            "key": key, "declared": route["query"]}


def cut_refusal(code: str) -> dict:
    """Dispatch's 400 answer with CODE to a later page's `as_of`, after which a whole-list reader reads the list again
    at the present: QUERY_KEY_UNKNOWN, production's answer naming `as_of` in its `key`
    (dispatch_v2/query-key-unknown-as-of.json), as a pod of a release that does not declare `as_of` answers it during a
    rolling release; AS_OF_NOT_SERVED or INVALID_AS_OF (dispatch://INFRA-6278's R7), a body of `code` and `error`
    only, as production's error body is."""
    if code == "QUERY_KEY_UNKNOWN":
        return json.loads((DATA / "query-key-unknown-as-of.json").read_text())
    return {"code": code, "error": f"fake: this list cannot answer the as_of it was sent ({code})"}


def page(route: str, rows: list, query: dict) -> dict:
    """One page of ROWS at the query's limit and offset, in production's envelope. A limit above the route's largest
    (BOUNDS) is refused."""
    default, largest = BOUNDS[route]
    try:
        limit, offset = int(query.get("limit", default)), int(query.get("offset", 0))
    except ValueError as e:
        raise Refused(400, {"code": "QUERY_INVALID", "error": f"fake: limit and offset are integers ({e})"}) from e
    if not 1 <= limit <= largest or offset < 0:
        raise Refused(400, {"code": "QUERY_INVALID",
                            "error": f"fake: limit {limit} is outside 1 to {largest}, or offset {offset} is below 0"})
    return {"items": rows[offset:offset + limit], "total": len(rows), "limit": limit, "offset": offset}


def inventory_gaps(rows: list[dict], recorded: dict[str, list[Call]]) -> tuple[list[str], list[Call]]:
    """The ids of the calls.json ROWS that no call of RECORDED served (200) matches by one of its signatures
    (`signatures`), and the calls of RECORDED that match no row."""
    made = [c for calls in recorded.values() for c in calls]
    served = {c.signature for c in made if c.status == 200}
    known = set().union(*map(signatures, rows))
    return [r["id"] for r in rows if not signatures(r) & served], [c for c in made if c.signature not in known]


def cut_routes() -> dict:
    """routes.json with each `at_cut` key of calls.json declared on its row's route, as a route that answers a list at
    one cut declares it: the table of a fake whose lists name a cut."""
    table = copy.deepcopy(routes())
    for row in calls():
        if row.get("at_cut"):
            route = _route(table["routes"], row["method"], row["path"])
            route["query"] = sorted({*route["query"], *row["at_cut"]})
    return table


@functools.cache
def captured_absent() -> str:
    """The Dispatch-As-Of-Absent header of production's answer to a page of an issue list at a cut
    (as-of-headers-v1-issues.txt), into the /api/v2 envelope: comma-joined RFC 6901 pointers with `*` in the row's
    place, `/items/*` where the earlier version has `/issues/*`. It names the members production leaves out most often,
    an issue's components."""
    headers = dict(line.split(": ", 1) for line in (SHAPES / "as-of-headers-v1-issues.txt").read_text().splitlines())
    return headers["Dispatch-As-Of-Absent"].replace("/issues/*", "/items/*")


def absent_header(*members: str) -> str:
    """A Dispatch-As-Of-Absent header of captured_absent's form that names MEMBERS, members of every row:
    `/items/*/<member>`, each escaped as RFC 6901 escapes a segment."""
    return ",".join("/items/*/" + m.replace("~", "~0").replace("/", "~1") for m in members)


def left_out(items: list[dict], header: str) -> list[dict]:
    """ITEMS, the rows of a page, as the page at a cut answers them: a copy without each member that a pointer of
    HEADER, a Dispatch-As-Of-Absent header, names (`/items/<row>/<member>/...`, <row> a row's index or `*`)."""
    out = copy.deepcopy(items)
    for pointer in header.split(","):
        _, envelope, row, *path = [s.replace("~1", "/").replace("~0", "~") for s in pointer.split("/")]
        assert envelope == "items" and path, f"{pointer}: no pointer to a member of a row"
        for parent in out if row == "*" else [out[int(row)]]:
            for member in path[:-1]:
                parent = parent.get(member) if isinstance(parent, dict) else None
            if isinstance(parent, dict):
                parent.pop(path[-1], None)
    return out


def document_routes(document: dict) -> list[dict]:
    """Each operation of an OpenAPI document outside /api/v2/_test/, as a route of routes.json."""
    out = []
    for path, item in document["paths"].items():
        if path.startswith(TEST_ROUTES):
            continue
        for operation in OPERATIONS:
            if operation in item:
                params = [*item.get("parameters", []), *item[operation].get("parameters", [])]
                out.append({"method": operation.upper(), "path": path,
                            "query": sorted({p["name"] for p in params if p.get("in") == "query"})})
    return sorted(out, key=lambda r: (r["path"], r["method"]))


def missing(document: dict) -> list[str]:
    """One line for each row of calls.json that `document` does not serve."""
    rows = calls()
    if not rows:
        raise SystemExit(f"{CALLS}: no calls to look up")
    served = document_routes(document)
    lines = []
    for row in rows:
        call = f"{row['id']} {row['program']} {row['method']} {row['path']}"
        route = _route(served, row["method"], row["path"])
        if route is None:
            lines.append(f"{call}: no operation of the document has this method and path")
        elif unknown := sorted(set(row["query"]) - set(route["query"])):
            lines.append(f"{call}: {route['method']} {route['path']} declares no query key {', '.join(unknown)}")
    return lines


def declared_cuts(document: dict) -> list[str]:
    """What `document` serves of the reads at one cut: for each `at_cut` key of each row of calls.json, `<id> <key>
    declared` or `<id> <key> not declared`; then `agents after declared` or `agents after not declared`."""
    served = document_routes(document)
    lines = []
    for row in calls():
        route = _route(served, row["method"], row["path"])
        lines += [f"{row['id']} {key} {'declared' if route and key in route['query'] else 'not declared'}"
                  for key in row.get("at_cut", [])]
    agents = _route(served, "GET", AGENTS)
    lines.append(f"agents after {'declared' if agents and 'after' in agents['query'] else 'not declared'}")
    return lines


def _get_json(url: str):
    """GET URL with no credential: production answers GET /api/v2 and /healthz without one."""
    with urllib.request.urlopen(urllib.request.Request(url), timeout=60) as response:
        return json.load(response)


def capture(commit: str | None) -> None:
    """Write routes.json from production's index and the OpenAPI document at `commit` (default: /healthz's)."""
    server = os.environ["DISPATCH_URL"].rstrip("/")
    index = _get_json(f"{server}/api/v2")
    items = index["items"]
    if not items or len(items) != index["total"]:
        raise SystemExit(f"GET {server}/api/v2: {len(items)} routes on the page of a total of {index['total']}")
    commit = commit or _get_json(f"{server}/healthz")["commit"]
    text = subprocess.run(["gh", "api", f"repos/cybermonklabs/legion/contents/{DOCUMENT}?ref={commit}",
                           "-H", "Accept: application/vnd.github.raw"],
                          check=True, stdout=subprocess.PIPE, text=True).stdout
    served = {(r["method"], r["path"]): r for r in document_routes(json.loads(text))}
    if absent := [f"{i['method']} {i['path']}" for i in items if (i["method"], i["path"]) not in served]:
        raise SystemExit(f"{DOCUMENT} at {commit} has no operation for these production routes: " + "; ".join(absent))
    table = sorted((served[(i["method"], i["path"])] for i in items), key=lambda r: (r["path"], r["method"]))
    read_at = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = ",\n".join(f"    {json.dumps(r)}" for r in table)
    ROUTES.write_text(f'{{\n  "commit": {json.dumps(commit)},\n  "read_at": {json.dumps(read_at)},\n'
                      f'  "routes": [\n{rows}\n  ]\n}}\n')
    print(f"{ROUTES}: {len(table)} routes of production's index, query keys at {commit}, read at {read_at}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Production Dispatch's /api/v2 routes, and the calls of the moved "
                                     "programs that an OpenAPI document does not serve.")
    commands = parser.add_subparsers(dest="command", required=True)
    read = commands.add_parser("capture", help="write routes.json from production (GET only)")
    read.add_argument("--commit", help="the cybermonklabs/legion commit of the document (default: /healthz's)")
    find = commands.add_parser("missing", help="print each row of calls.json that the document does not serve, then "
                               "whether it declares each key a read at one cut sends")
    find.add_argument("document", type=Path, help="an OpenAPI document (dispatch-openapi-v2.json)")
    args = parser.parse_args(argv)
    if args.command == "capture":
        capture(args.commit)
        return 0
    document = json.loads(args.document.read_text())
    lines = missing(document)
    for line in lines + declared_cuts(document):
        print(line)
    return 1 if lines else 0


if __name__ == "__main__":
    sys.exit(main())
