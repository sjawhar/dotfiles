#!/usr/bin/env python3
"""The /api/v2 routes that production Dispatch serves, and the check that a call of a moved program is one of them
(dispatch://INFRA-4077).

dispatch_v2/routes.json holds each route of production's `GET /api/v2` index, sorted by path then method: its method,
its path template, and the names of its `in: query` parameters in packages/contracts/schemas/dispatch-openapi-v2.json
of cybermonklabs/legion at the commit that production's /healthz named. It names that commit and the time of the
read. The document's /api/v2/_test/* operations are not in it. dispatch_v2/calls.json holds each /api/v2 call of the
programs that moved (the route map of dispatch://INFRA-4077/artifact/plan-md): a row id, the program, the method, the
route template as routes.json names it, and the query keys that the call sends.

check(method, url, body=None) returns the route of routes.json that serves a call. `url` is absolute or a path. A
{param} segment of a route matches any segment but an empty one, and where two routes match, the one with a literal
segment at the first segment where they differ wins, as in Go's ServeMux, which serves Dispatch. So a call of
/api/v2/asks/open is a call of `GET /api/v2/asks/{id}`. check raises AssertionError, which names the call (its body
too, when given), when no route has the method and path, and when the call sends a query key that the route does not
declare: Dispatch refuses such a key with 400 QUERY_KEY_UNKNOWN. Query keys are compared by name. routes.json holds
no request body schema, so check does not judge a body.

As a program it has two commands. No test runs either against a network.

  dispatch_v2_routes.py capture [--commit SHA]
      Writes routes.json from production, with GET requests only: $DISPATCH_URL/api/v2 with the bearer token in the
      file $DISPATCH_TOKEN_FILE (the token is never printed), $DISPATCH_URL/healthz for the commit (unless --commit
      names it), and the OpenAPI document at that commit through `gh api`. It fails when a production route has no
      operation in the document.
  dispatch_v2_routes.py missing OPENAPI.json
      Prints each row of calls.json that the document does not serve (no operation for its method and path, or an
      operation that does not declare one of its query keys) and exits 1 when it prints one; else it prints nothing
      and exits 0.

The fixtures of this move are answers of production, read with GET only. With $S a directory from `mktemp -d`, and
the token kept out of every command's arguments (scripts/AGENTS.md):

  printf 'Authorization: Bearer %s\\n' "$(cat "$DISPATCH_TOKEN_FILE")" >"$S/auth"   # printf is a shell builtin
  U="$DISPATCH_URL"

each URL below is read with `curl -fsS -H @"$S/auth" "<URL>"`:

- scripts/tests/dispatch_v2/routes.json (`capture` makes these three reads): "$U/api/v2" for the method and path of
  each route; `curl -fsS "$U/healthz"` for `commit`; and
  gh api "repos/cybermonklabs/legion/contents/packages/contracts/schemas/dispatch-openapi-v2.json?ref=<commit>" \\
      -H "Accept: application/vnd.github.raw"
  for each operation's `in: query` parameter names.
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
- messages-infra-460.json: "$U/api/v2/issues/INFRA-460/messages?limit=2".
- query-key-unknown.json, the refusal of an undeclared query key (read with -sS, not -fsS, to keep the 400 answer):
  "$U/api/v2/issues?updated_since=2026-11-30T00:00:00Z".
- post-message.json, the 201 answer of the standup POST: not production, which takes no write from this move, but the
  local Dispatch stack of the same-result harness: POST /api/v2/issues/<KEY>/messages with the standup body.
- scripts/tests/dispatch_v2/sami-said.json: "$U/api/v2/issues?updated_from=<T>&limit=2",
  "$U/api/v2/issues/<key>/events?sort=-seq&limit=1".
"""

from __future__ import annotations

import argparse
import datetime as dt
import functools
import json
import os
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

DATA = Path(__file__).resolve().parent / "dispatch_v2"
ROUTES = DATA / "routes.json"
CALLS = DATA / "calls.json"
DOCUMENT = "packages/contracts/schemas/dispatch-openapi-v2.json"
TEST_ROUTES = "/api/v2/_test/"
OPERATIONS = ("get", "put", "post", "delete", "patch", "head", "options", "trace")


@functools.cache
def routes() -> dict:
    """routes.json: {commit, read_at, routes: [{method, path, query}]}."""
    return json.loads(ROUTES.read_text())


@functools.cache
def calls() -> list[dict]:
    """The rows of calls.json: [{id, program, method, path, query}]."""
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


def check(method: str, url: str, body=None) -> dict:
    """The route of routes.json that serves this call; AssertionError, naming the call, where none does."""
    table = routes()
    parts = urllib.parse.urlsplit(url)
    call = f"{method} {url}" + ("" if body is None else f" with body {body!r:.300}")
    route = _route(table["routes"], method, parts.path)
    if route is None:
        raise AssertionError(f"{call}: no route of routes.json (commit {table['commit'][:8]}) has this "
                             "method and path")
    keys = {k for k, _ in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)}
    if unknown := sorted(keys - set(route["query"])):
        raise AssertionError(f"{call}: {route['method']} {route['path']} declares no query key {', '.join(unknown)} "
                             f"(it declares {', '.join(route['query']) or 'none'})")
    return route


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


def _get_json(url: str, token: str | None = None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as response:
        return json.load(response)


def capture(commit: str | None) -> None:
    """Write routes.json from production's index and the OpenAPI document at `commit` (default: /healthz's)."""
    server = os.environ["DISPATCH_URL"].rstrip("/")
    token = Path(os.environ["DISPATCH_TOKEN_FILE"]).read_text().strip()
    index = _get_json(f"{server}/api/v2", token)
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
    find = commands.add_parser("missing", help="print each row of calls.json that the document does not serve")
    find.add_argument("document", type=Path, help="an OpenAPI document (dispatch-openapi-v2.json)")
    args = parser.parse_args(argv)
    if args.command == "capture":
        capture(args.commit)
        return 0
    lines = missing(json.loads(args.document.read_text()))
    for line in lines:
        print(line)
    return 1 if lines else 0


if __name__ == "__main__":
    sys.exit(main())
