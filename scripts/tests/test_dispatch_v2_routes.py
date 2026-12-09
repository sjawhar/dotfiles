#!/usr/bin/env python3
"""scripts/tests/dispatch_v2_routes.py: each call of dispatch_v2/calls.json is a route of dispatch_v2/routes.json, the
calls of an edit that changes only the API version in each path are refused, a read at one cut sends `as_of` only where
the table declares it, each read at one cut uses the members its reader keeps a row by, `missing` names each call that
an OpenAPI document does not serve and what it declares of the reads at one cut, a parameter by `$ref` is resolved or
refused, and `capture` reads the document it is given. No test reads a network: each document is built in the test,
and `capture` reads a fake production on 127.0.0.1."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import http.server
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dispatch_v2_routes  # noqa: E402 - found through the path above

SERVER = "http://127.0.0.1:8766"
# Values of the shape each program sends for each path parameter; any other parameter gets "sample-<name>".
SAMPLES = {"key": "BET-3", "id": "126d9a81-66c9-4ad9-906c-3fea282a6494", "number": "3"}

# The calls that an edit of the prefix alone makes: each has no /api/v2 route, or sends a key its route does not
# declare. Each pairs with the reason it is refused.
PREFIX_ONLY = [
    ("/api/v2/asks/open?project=INFRA", "GET /api/v2/asks/{id} declares no query key project"),
    ("/api/v2/issues/BET-1/artifacts/plan-md/versions/3", "no route of routes.json"),
    ("/api/v2/issues/BET-83/artifacts/x-script-md/text", "no route of routes.json"),
    ("/api/v2/artifacts/A/text", "no route of routes.json"),
    ("/api/v2/issues?updated_since=T", "GET /api/v2/issues declares no query key updated_since"),
    ("/api/v2/issues/K/events?order=desc&limit=1", "GET /api/v2/issues/{key}/events declares no query key order"),
]
CUT = "2026-12-01T05:06:07.123456+00:00"  # an instant a first page's Dispatch-As-Of can name, sent as `as_of`
# The members by which api_list and list_rows keep each row once in an issues or projects list read at one cut.
READ_KEYS = {
    "/api/v2/projects": {"key"},
    "/api/v2/issues": {"key"},
}


def filled(row: dict) -> str:
    """The row's call as a program makes it: its template with sample values, and each of its query keys."""
    path = re.sub(r"\{([^{}]+)\}", lambda m: SAMPLES.get(m.group(1), f"sample-{m.group(1)}"), row["path"])
    query = urllib.parse.urlencode({k: "1" for k in row["query"]})
    return f"{SERVER}{path}" + (f"?{query}" if query else "")


def route_of(row: dict) -> tuple[str, str]:
    return row["method"], row["path"]


def document(table: list[dict]) -> dict:
    """A minimal OpenAPI document: each route's path, method and `in: query` parameters."""
    paths: dict[str, dict] = {}
    for route in table:
        params = [{"name": k, "in": "query", "schema": {"type": "string"}} for k in route["query"]]
        paths.setdefault(route["path"], {})[route["method"].lower()] = {"parameters": params}
    return {"openapi": "3.1.0", "info": {"title": "routes.json", "version": "0"}, "paths": paths}


class FakeProduction(http.server.BaseHTTPRequestHandler):
    """The two reads of production that `capture` makes with no credential: GET /api/v2, an index of two routes, and
    GET /healthz, a commit."""
    INDEX = [{"method": "POST", "path": "/api/v2/issues/{key}/comments"}, {"method": "GET", "path": "/api/v2/issues"}]
    COMMIT = "f6e96953" + "0" * 32

    def log_message(self, *args):
        pass

    def do_GET(self):
        answers = {"/api/v2": {"items": self.INDEX, "total": len(self.INDEX)}, "/healthz": {"commit": self.COMMIT}}
        if self.path not in answers:
            self.send_error(404)
            return
        data = json.dumps(answers[self.path]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class RouteTable(unittest.TestCase):
    def test_each_call_of_calls_json_is_served_by_the_table(self) -> None:
        rows = dispatch_v2_routes.calls()
        self.assertTrue(rows, "calls.json holds no call")
        self.assertEqual(len(rows), len({r["id"] for r in rows}), "two rows of calls.json share an id")
        refused = []
        for row in rows:
            try:
                route = dispatch_v2_routes.check(row["method"], filled(row))
            except AssertionError as e:
                refused.append(f"{row['id']}: {e}")
            else:
                if route["path"] != row["path"]:
                    refused.append(f"{row['id']}: served by {route['method']} {route['path']}, not {row['path']}")
        self.assertEqual(refused, [])

    def test_the_calls_of_a_prefix_only_edit_are_refused(self) -> None:
        served = []
        for url, reason in PREFIX_ONLY:
            try:
                route = dispatch_v2_routes.check("GET", url)
            except AssertionError as e:
                self.assertIn(f"GET {url}: ", str(e))
                self.assertIn(reason, str(e))
            else:
                served.append(f"GET {url} is served by {route['method']} {route['path']}")
        self.assertEqual(served, [])

    def test_the_cut_key_is_refused_where_the_table_does_not_declare_it(self) -> None:
        """A later page of a read at one cut sends `as_of`. On routes.json, which declares it on no route of a read by
        offset, check refuses a call of SS1 with it, as production answers 400 QUERY_KEY_UNKNOWN; on a copy of the table
        that declares it on SS1's route, and on cut_routes, the same call is served."""
        table = dispatch_v2_routes.routes()
        row = next(r for r in dispatch_v2_routes.calls() if r["id"] == "SS1")
        self.assertEqual(row["at_cut"], ["as_of"])
        self.assertNotIn("as_of", next(r for r in table["routes"] if route_of(r) == route_of(row))["query"])
        url = f"{filled(row)}&{urllib.parse.urlencode({'as_of': CUT})}"
        with self.assertRaises(dispatch_v2_routes.QueryKeyUnknown) as e:
            dispatch_v2_routes.check("GET", url)
        self.assertEqual((e.exception.route["path"], e.exception.keys), (row["path"], ["as_of"]))
        self.assertIn(f"GET {url}: GET {row['path']} declares no query key as_of", str(e.exception))
        declares = copy.deepcopy(table)
        route = next(r for r in declares["routes"] if route_of(r) == route_of(row))
        route["query"] = sorted([*route["query"], "as_of"])
        cut = dispatch_v2_routes.cut_routes()
        for name, served in (("the copy", declares), ("cut_routes", cut)):
            with self.subTest(table=name), mock.patch.object(dispatch_v2_routes, "routes", lambda t=served: t):
                self.assertEqual(dispatch_v2_routes.check("GET", url)["path"], row["path"])
        # cut_routes adds `as_of` to the route of each row that holds it, and changes nothing else.
        at_cut = {route_of(r) for r in dispatch_v2_routes.calls() if r.get("at_cut")}
        want = [{**r, "query": sorted([*r["query"], "as_of"])} if route_of(r) in at_cut else r for r in table["routes"]]
        self.assertEqual(cut["routes"], want)
        self.assertEqual(len(at_cut), 2)  # projects (E2), issues (SS1, E3)

    def test_each_cut_row_uses_its_readers_key(self) -> None:
        """Each `at_cut` row's `uses` holds the members its reader keeps a row by (READ_KEYS), so a later page at the
        cut that leaves one of them out sends the read back to the present instead of merging two rows."""
        def lacking(rows: list[dict]) -> list[str]:
            return [f"{r['id']} lacks {sorted(READ_KEYS[r['path']] - set(r['uses']))}" for r in rows
                    if not READ_KEYS[r["path"]] <= set(r["uses"])]

        rows = [r for r in dispatch_v2_routes.calls() if r.get("at_cut")]
        self.assertEqual({r["path"] for r in rows}, set(READ_KEYS))
        self.assertEqual(lacking(rows), [])
        # The control: a row whose `uses` loses a member of its key is named.
        e2, ss1 = (next(r for r in rows if r["id"] == i) for i in ("E2", "SS1"))
        self.assertEqual(lacking([{**e2, "uses": []}, {**ss1, "uses": [m for m in ss1["uses"] if m != "key"]}]),
                         ["E2 lacks ['key']", "SS1 lacks ['key']"])

    def test_missing_names_each_call_a_document_does_not_serve(self) -> None:
        table = dispatch_v2_routes.routes()["routes"]
        rows = dispatch_v2_routes.calls()
        # The document loses E2's projects route and the updated_from key of SS1's issues route.
        gone = route_of(next(r for r in rows if r["id"] == "E2"))
        cut, key = route_of(next(r for r in rows if r["id"] == "SS1")), "updated_from"
        self.assertNotEqual(gone, cut)
        part = []
        for route in table:
            if route_of(route) == gone:
                continue
            if route_of(route) == cut:
                self.assertIn(key, route["query"])
                route = {**route, "query": [k for k in route["query"] if k != key]}
            part.append(route)
        self.assertEqual(len(part), len(table) - 1)
        # What `missing` must print: each row of the lost route, and each row of the other route that sends the key.
        want = {r["id"]: f"{r['method']} {r['path']}: no operation" for r in rows if route_of(r) == gone}
        want |= {r["id"]: f"declares no query key {key}" for r in rows if route_of(r) == cut and key in r["query"]}
        # A third document serves every row and declares `as_of` on SS1's route, which routes.json does not declare.
        ss1_route = route_of(next(r for r in rows if r["id"] == "SS1"))
        added = {ss1_route: "as_of"}
        self.assertEqual([r for r in table if route_of(r) in added and added[route_of(r)] in r["query"]], [])
        declares = [{**r, "query": sorted([*r["query"], added[route_of(r)]])} if route_of(r) in added else r
                    for r in table]
        # After those lines, whatever the document serves, `missing` prints whether it declares `as_of` on the route
        # of each read by offset (SS1, E2, E3). These lines do not change its exit status.
        by_offset = [r for r in rows if "offset" in r["query"]]
        self.assertEqual(len(by_offset), 3)
        self.assertEqual([r["id"] for r in rows if r.get("at_cut") == ["as_of"]], [r["id"] for r in by_offset])
        self.assertEqual([r["id"] for r in rows if r.get("uses")], [r["id"] for r in by_offset])
        undeclared = [f"{r['id']} as_of not declared" for r in by_offset]
        declared = [f"{r['id']} as_of {'declared' if route_of(r) == ss1_route else 'not declared'}" for r in by_offset]
        self.assertIn("SS1 as_of declared", declared)
        with tempfile.TemporaryDirectory() as tmp:
            runs = []
            for name, routes in (("whole", table), ("part", part), ("declares", declares)):
                path = Path(tmp, f"{name}.json")
                path.write_text(json.dumps(document(routes)))
                runs.append(subprocess.run([sys.executable, dispatch_v2_routes.__file__, "missing", str(path)],
                                           check=False, capture_output=True, text=True, timeout=60))
        whole, partial, cuts = runs
        self.assertEqual((whole.returncode, whole.stdout, whole.stderr), (0, "\n".join(undeclared) + "\n", ""))
        self.assertEqual((cuts.returncode, cuts.stdout, cuts.stderr), (0, "\n".join(declared) + "\n", ""))
        self.assertEqual((partial.returncode, partial.stderr), (1, ""))
        lines = partial.stdout.splitlines()
        named = lines[:len(lines) - len(undeclared)]
        self.assertEqual(lines[len(named):], undeclared)
        printed = {line.split(" ", 1)[0]: line for line in named}
        self.assertEqual(len(printed), len(named), partial.stdout)
        self.assertEqual(sorted(printed), sorted(want))
        for row_id, line in printed.items():
            self.assertIn(want[row_id], line)

    def test_a_parameter_with_no_in_is_resolved_or_refused(self) -> None:
        """A parameter by `$ref` is the parameter of the document's components/parameters that it names, kept when that
        one is `in: query`. One whose `$ref` does not resolve, or that has neither `in` nor `$ref`, is refused: dropped,
        it would make a key the document declares look undeclared."""
        path = "/api/v2/issues/{key}/events"

        def built(*params: dict) -> dict:
            return {"openapi": "3.1.0", "info": {"title": "parameters", "version": "0"},
                    "components": {"parameters": {"Limit": {"name": "limit", "in": "query",
                                                            "schema": {"type": "integer"}},
                                                  "Key": {"name": "key", "in": "path", "required": True},
                                                  "Alias": {"$ref": "#/components/parameters/Limit"}},
                                   "schemas": {"Limit": {"type": "integer"}}},
                    "paths": {path: {"parameters": [{"$ref": "#/components/parameters/Key"}],
                                     "get": {"parameters": list(params)}}}}

        served = dispatch_v2_routes.document_routes(built({"$ref": "#/components/parameters/Limit"},
                                                          {"name": "after", "in": "query"}))
        self.assertEqual(served, [{"method": "GET", "path": path, "query": ["after", "limit"]}])
        for case, param, named in (
                ("missing", {"$ref": "#/components/parameters/Gone"}, "#/components/parameters/Gone"),
                ("in another file", {"$ref": "other.json#/components/parameters/Limit"},
                 "other.json#/components/parameters/Limit"),
                ("not a parameter", {"$ref": "#/components/schemas/Limit"}, "#/components/schemas/Limit"),
                ("a parameter with no in", {"$ref": "#/components/parameters/Alias"}, "#/components/parameters/Alias"),
                ("neither in nor $ref", {"name": "limit"}, "neither `in` nor `$ref`")):
            with self.subTest(case), self.assertRaises(SystemExit) as e:
                dispatch_v2_routes.document_routes(built({"name": "after", "in": "query"}, param))
            self.assertIn(f"GET {path}", str(e.exception))
            self.assertIn(named, str(e.exception))


class Capture(unittest.TestCase):
    def test_capture_reads_the_document_it_is_given(self) -> None:
        """With --document, capture reads the loopback server's index and /healthz and the document in that file,
        records its routes, query keys, commit and file sha256, and runs no command. With --release too, it also
        records the release; --release alone is refused with an argparse error."""
        given = {"openapi": "3.1.0", "info": {"title": "release", "version": "0"}, "paths": {
            "/api/v2/issues": {"get": {"parameters": [{"name": "project", "in": "query"},
                                                      {"name": "limit", "in": "query"}]}},
            "/api/v2/issues/{key}/comments": {"parameters": [{"name": "key", "in": "path", "required": True}],
                                              "post": {"parameters": [{"name": "session", "in": "query"}]}},
            "/api/v2/projects": {"get": {"parameters": [{"name": "offset", "in": "query"}]}}}}
        want = [{"method": "GET", "path": "/api/v2/issues", "query": ["limit", "project"]},
                {"method": "POST", "path": "/api/v2/issues/{key}/comments", "query": ["session"]}]
        tag = "legion-envoy-v9.9.9"
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeProduction)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        # no_proxy: a proxy of the environment would carry the reads off the machine.
        env = {"DISPATCH_URL": f"http://127.0.0.1:{server.server_port}/", "no_proxy": "127.0.0.1"}
        try:
            with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, env), \
                    mock.patch.object(dispatch_v2_routes, "ROUTES", Path(tmp, "routes.json")) as routes:
                path = Path(tmp, "dispatch-openapi-v2.json")
                path.write_text(json.dumps(given, indent=2))  # not as capture would print it: the sha256 is the file's
                sha = hashlib.sha256(path.read_bytes()).hexdigest()
                with self.assertRaises(SystemExit) as e, contextlib.redirect_stderr(io.StringIO()):
                    dispatch_v2_routes.main(["capture", "--release", tag])
                self.assertEqual(e.exception.code, 2)
                for extra in ([], ["--release", tag]):
                    with self.subTest(argv=extra), contextlib.redirect_stdout(io.StringIO()), \
                            mock.patch("subprocess.run", side_effect=AssertionError("capture ran a command")) as run:
                        self.assertEqual(dispatch_v2_routes.main(["capture", "--document", str(path), *extra]), 0)
                        run.assert_not_called()
                        written = json.loads(routes.read_text())
                        self.assertEqual(written, {"commit": FakeProduction.COMMIT, "read_at": written["read_at"],
                                                   "document_sha256": sha, **({"release": tag} if extra else {}),
                                                   "routes": want})
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
