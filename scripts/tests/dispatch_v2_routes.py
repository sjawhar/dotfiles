#!/usr/bin/env python3
"""Check that each call made by the scripts uses a route and query keys served by Dispatch's /api/v2.

dispatch_v2/routes.json holds each operation of Dispatch's /api/v2 OpenAPI document, sorted by path then method: its
method, its path template, and the names of its `in: query` parameters (a parameter by `$ref` is the one of the
document's #/components/parameters/ that it names). The document is packages/contracts/schemas/dispatch-openapi-v2.json
of cybermonklabs/legion, Dispatch's public repository, at the commit that routes.json names; `document_sha256` is the
sha256 of the document's bytes. The document's /api/v2/_test/* operations are not in it.
dispatch_v2/calls.json holds each /api/v2 call of the programs: a row id, the program, the method, the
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
Dispatch's envelope; key_unknown, Dispatch's QUERY_KEY_UNKNOWN answer; params_of; signature, a row of calls.json
as a recorded call's signature, and signatures, each signature a call of the row can have (its `at_cut` keys too);
inventory_gaps, which their inventory tests assert empty; cut_routes, routes.json with each `at_cut` key declared on
its row's route, the table of a fake whose lists answer at a cut; and what a later page at that cut answers:
captured_absent, a `Dispatch-As-Of-Absent` header as Dispatch sends it, absent_header, a header of that form for other
members, left_out, a page's rows without what such a header names, and cut_refusal, a refusal of its `as_of`.

As a program it has two commands. No test runs either against a network.

  dispatch_v2_routes.py capture --commit SHA [--document PATH]
      Writes routes.json from the document at SHA, a full commit SHA of cybermonklabs/legion. With --document, the
      document at PATH: the file, or the directory that the repository splits the document into (`assemble`). Else
      the commit's document, read with git from the public repository (`fetch_document`). It reads no Dispatch server.
      It fails when a parameter has no `in` and its `$ref` names no parameter of the document's
      #/components/parameters/.
  dispatch_v2_routes.py missing OPENAPI.json
      Prints each row of calls.json that the document does not serve (no operation for its method and path, or an
      operation that does not declare one of its query keys). Then, for each `at_cut` key of each row, `<id> <key>
      declared` or `<id> <key> not declared` (on the three reads by offset, SS1, E2 and E3, `<id> as_of ...`).
      These lines record what the document serves and do not change the exit status: 1 when a row is not served,
      else 0.

The other fixtures hold the shape of Dispatch's GET answers, with synthetic identities and project data.
To compare a shape with a Dispatch server's answer, a read that needs a credential runs inside `dispatch proxy`,
which adds this session's credential, so no command holds one (scripts/AGENTS.md); with $S a
directory from `mktemp -d`:

  dispatch proxy --socket "$S/s" -- bash -c '<the reads>'
  U=http://dispatch   # the proxy reads the path and the query, not the host

each URL below is read inside it with `curl -fsS --unix-socket "$DISPATCH_PROXY_SOCKET" "<URL>"`:

- scripts/tests/dispatch_v2/lists.json, the projects and issues lists (an envelope with `total` above `limit`):
  "$U/api/v2/projects?limit=2", "$U/api/v2/issues?project=<project>&limit=2".
- events.json in that directory, an events envelope: "$U/api/v2/issues/<key>/events?after=10&limit=2".
- message.json in that directory: "$U/api/v2/messages/<id>".
- as-of-headers-v1-issues.txt gives the earlier API version's response headers for a page read at a cut.
  Its pointers name `/issues/*`, that version's list member, where `/api/v2` names `/items/*`.
- query-key-unknown.json, the refusal of an undeclared query key (read with -sS, not -fsS, to keep the 400 answer):
  "$U/api/v2/issues?updated_since=2026-11-30T00:00:00Z".
- query-key-unknown-as-of.json, the same refusal naming `as_of` on a later page of an issue list, as a server of a
  release whose issues route does not declare the key answers it:
  "$U/api/v2/issues?project=<project>&limit=2&offset=2&as_of=<RFC 3339 time>".
- sami-said.json: "$U/api/v2/issues?updated_from=<T>&limit=2", "$U/api/v2/issues/<key>/events?sort=-seq&limit=1".
"""

from __future__ import annotations

import argparse
import copy
import functools
import hashlib
import itertools
import json
import re
import subprocess
import sys
import tempfile
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

DATA = Path(__file__).resolve().parent / "dispatch_v2"
ROUTES = DATA / "routes.json"
CALLS = DATA / "calls.json"
REPOSITORY = "https://github.com/cybermonklabs/legion.git"
DOCUMENT = "packages/contracts/schemas/dispatch-openapi-v2.json"
PARAMETERS = "#/components/parameters/"
TEST_ROUTES = "/api/v2/_test/"
OPERATIONS = ("get", "put", "post", "delete", "patch", "head", "options", "trace")


@functools.cache
def routes() -> dict:
    """routes.json: {commit, document_sha256, routes: [{method, path, query}]}."""
    return json.loads(ROUTES.read_text())


def refusal_routes(declared_issue_keys: list[str]) -> dict:
    """Fixed routes for replaying the issues refusal of dispatch_v2/query-key-unknown.json, whatever routes.json
    holds."""
    return {"commit": "fixture", "routes": [
        {"method": "GET", "path": "/api/v2/issues", "query": declared_issue_keys},
        {"method": "GET", "path": "/api/v2/issues/{key}/events", "query": ["limit", "sort"]},
        {"method": "GET", "path": "/api/v2/projects", "query": ["include", "limit", "offset", "session"]},
    ]}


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


BOUNDS = {
    "/api/v2/projects": (50, 200),
    "/api/v2/issues": (50, 250),
    "/api/v2/issues/{key}/events": (200, 200),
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
    """An error answer of a fake: its status and its body, in Dispatch's shape (code and error)."""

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
    """Dispatch's answer to a query key that ROUTE does not declare (dispatch_v2/query-key-unknown.json)."""
    return {"code": "QUERY_KEY_UNKNOWN",
            "error": f'this route does not declare the query key "{key}"; it declares {", ".join(route["query"])}',
            "key": key, "declared": route["query"]}


def cut_refusal(code: str) -> dict:
    """Dispatch's 400 answer with CODE to a later page's `as_of`, after which a whole-list reader reads the list again
    at the present: QUERY_KEY_UNKNOWN, Dispatch's answer naming `as_of` in its `key`
    (dispatch_v2/query-key-unknown-as-of.json), as a server of an older release, which does not declare `as_of`,
    answers it during a rolling release; AS_OF_NOT_SERVED or INVALID_AS_OF, a body of `code` and `error`
    only, as Dispatch's error body is."""
    if code == "QUERY_KEY_UNKNOWN":
        return json.loads((DATA / "query-key-unknown-as-of.json").read_text())
    return {"code": code, "error": f"fake: this list cannot answer the as_of it was sent ({code})"}


def page(route: str, rows: list, query: dict) -> dict:
    """One page of ROWS at the query's limit and offset, in Dispatch's envelope. A limit above the route's largest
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
    """The Dispatch-As-Of-Absent header of Dispatch's answer to a page of an issue list at a cut
    (as-of-headers-v1-issues.txt), into the /api/v2 envelope: comma-joined RFC 6901 pointers with `*` in the row's
    place, `/items/*` where the earlier version has `/issues/*`. It names members of an issue's components."""
    headers = dict(line.split(": ", 1) for line in (DATA / "as-of-headers-v1-issues.txt").read_text().splitlines())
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


def _parameter(document: dict, operation: str, parameter: dict) -> dict:
    """PARAMETER of OPERATION (`<METHOD> <path>`), or, where it has no `in`, the parameter of the document's
    #/components/parameters/ that its `$ref` names. SystemExit where neither has an `in`: dropped, the parameter would
    make a key that the document declares look undeclared."""
    if "in" in parameter:
        return parameter
    ref = parameter.get("$ref")
    if ref is None:
        raise SystemExit(f"{operation}: a parameter has neither `in` nor `$ref`: {json.dumps(parameter)}")
    named = document.get("components", {}).get("parameters", {}).get(ref.removeprefix(PARAMETERS)) \
        if ref.startswith(PARAMETERS) else None
    if not isinstance(named, dict) or "in" not in named:
        raise SystemExit(f"{operation}: the $ref {ref} of a parameter names no parameter with an `in` at "
                         f"{PARAMETERS}<name> of the document")
    return named


def document_routes(document: dict) -> list[dict]:
    """Each operation of an OpenAPI document outside /api/v2/_test/, as a route of routes.json. A parameter by `$ref`
    is the one of the document's #/components/parameters/ that it names."""
    out = []
    for path, item in document["paths"].items():
        if path.startswith(TEST_ROUTES):
            continue
        for operation in OPERATIONS:
            if operation in item:
                method = operation.upper()
                params = [_parameter(document, f"{method} {path}", p)
                          for p in [*item.get("parameters", []), *item[operation].get("parameters", [])]]
                out.append({"method": method, "path": path,
                            "query": sorted({p["name"] for p in params if p["in"] == "query"})})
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
    declared` or `<id> <key> not declared`."""
    served = document_routes(document)
    lines = []
    for row in calls():
        route = _route(served, row["method"], row["path"])
        lines += [f"{row['id']} {key} {'declared' if route and key in route['query'] else 'not declared'}"
                  for key in row.get("at_cut", [])]
    return lines


def _object(entries: list[tuple[str, str]]) -> str:
    """A JSON object of ENTRIES, each a key and its value's JSON text, two spaces deeper per level."""
    if not entries:
        return "{}"
    members = []
    for key, raw in entries:
        indented = raw.replace("\n", "\n  ")
        members.append(f"  {json.dumps(key, ensure_ascii=False)}: {indented}")
    return "{\n" + ",\n".join(members) + "\n}"


def assemble(directory: Path) -> bytes:
    """The OpenAPI document split into DIRECTORY, byte for byte as cybermonklabs/legion's
    packages/contracts/scripts/openapi-files.ts assembles it, so that its sha256 is the one of the document the
    repository builds. metadata.json holds `openapi`, `info` and the names of the component sections;
    paths/<path>.json holds a path's item, and components/<section>/<name>.json a component; each file name is
    percent-encoded. Each entry is its file's text without its trailing white space."""
    metadata = json.loads((directory / "metadata.json").read_text(encoding="utf-8"))
    paths: list[tuple[str, str]] = []
    components: dict[str, list[tuple[str, str]]] = {section: [] for section in metadata["components"]}
    for file in directory.rglob("*"):
        parts = file.relative_to(directory).parts
        if file.is_dir() or parts == ("metadata.json",):
            continue
        if not file.name.endswith(".json"):
            raise SystemExit(f"{file}: an entry of the split document that is not a .json file")
        raw = file.read_text(encoding="utf-8").rstrip()
        _ = json.loads(raw)
        entry = (urllib.parse.unquote(file.name.removesuffix(".json")), raw)
        section = urllib.parse.unquote(parts[1]) if len(parts) == 3 and parts[0] == "components" else None
        if len(parts) == 2 and parts[0] == "paths":
            paths.append(entry)
        elif section in components:
            components[section].append(entry)
        else:
            raise SystemExit(f"{file}: neither a path nor a component of a section that metadata.json names")
    source = _object([
        ("openapi", json.dumps(metadata["openapi"], ensure_ascii=False)),
        ("info", json.dumps(metadata["info"], ensure_ascii=False, indent=2)),
        ("paths", _object(sorted(paths))),
        ("components", _object(sorted((name, _object(sorted(entries))) for name, entries in components.items()))),
    ])
    # openapi-files.ts escapes these as Go's json.Encoder does.
    return (re.sub("[<>&\u2028\u2029]", lambda m: f"\\u{ord(m[0]):04x}", source) + "\n").encode()


def read_document(path: Path) -> bytes:
    """The document at PATH: the file's bytes, or the document assembled from a split directory (`assemble`)."""
    return assemble(path) if path.is_dir() else path.read_bytes()


def fetch_document(commit: str) -> bytes:
    """The document at COMMIT of REPOSITORY, read with git: one fetch of that commit with no file contents, then the
    contents of the document's file or directory alone. The file where the commit holds one, else the document
    assembled from the directory that the commit splits it into."""
    split = DOCUMENT.removesuffix(".json")
    with tempfile.TemporaryDirectory() as tmp:
        for args in (["init", "-q"], ["remote", "add", "origin", REPOSITORY],
                     ["fetch", "-q", "--depth", "1", "--filter=blob:none", "origin", commit],
                     ["sparse-checkout", "set", "--no-cone", f"/{DOCUMENT}", f"/{split}/"],
                     ["checkout", "-q", "--detach", commit]):
            _ = subprocess.run(["git", "-C", tmp, *args], check=True)
        root = Path(tmp)
        if (root / DOCUMENT).is_file():
            return (root / DOCUMENT).read_bytes()
        if (root / split).is_dir():
            return assemble(root / split)
        raise SystemExit(f"{REPOSITORY} at {commit} holds neither {DOCUMENT} nor {split}/")


def full_commit(value: str) -> str:
    """VALUE, a full commit SHA as git prints it (40 lower-case hexadecimal digits); argparse's refusal of anything
    else, such as a ref name or a short SHA, which can name another commit later."""
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a full commit SHA (40 lower-case hexadecimal digits)")
    return value


def capture(commit: str, document: Path | None = None) -> None:
    """Write routes.json from the document at COMMIT of cybermonklabs/legion: the file or split directory DOCUMENT
    where given, else the commit's document in REPOSITORY (`fetch_document`)."""
    data = fetch_document(commit) if document is None else read_document(document)
    sha256 = hashlib.sha256(data).hexdigest()
    table = document_routes(json.loads(data))
    fields = "".join(f"  {json.dumps(k)}: {json.dumps(v)},\n"
                     for k, v in {"commit": commit, "document_sha256": sha256}.items())
    rows = ",\n".join(f"    {json.dumps(r)}" for r in table)
    ROUTES.write_text(f'{{\n{fields}  "routes": [\n{rows}\n  ]\n}}\n')
    source = document or f"{REPOSITORY} {DOCUMENT}"
    print(f"{ROUTES}: {len(table)} routes of {source} at {commit}, sha256 {sha256}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dispatch's /api/v2 routes from its public OpenAPI document, and the "
                                     "calls of the moved programs that an OpenAPI document does not serve.")
    commands = parser.add_subparsers(dest="command", required=True)
    read = commands.add_parser("capture", help="write routes.json from Dispatch's OpenAPI document at a commit")
    read.add_argument("--commit", type=full_commit, required=True,
                      help="the full SHA of the cybermonklabs/legion commit of the document")
    read.add_argument("--document", type=Path, help="the commit's OpenAPI document, from this file or split directory "
                      f"(default: {DOCUMENT} at the commit, read with git from {REPOSITORY})")
    find = commands.add_parser("missing", help="print each row of calls.json that the document does not serve, then "
                               "whether it declares each key a read at one cut sends")
    find.add_argument("document", type=Path, help="an OpenAPI document (dispatch-openapi-v2.json)")
    args = parser.parse_args(argv)
    if args.command == "capture":
        capture(args.commit, args.document)
        return 0
    document = json.loads(args.document.read_text())
    lines = missing(document)
    for line in lines + declared_cuts(document):
        print(line)
    return 1 if lines else 0


if __name__ == "__main__":
    sys.exit(main())
