#!/usr/bin/env python3
"""scripts/tests/dispatch_v2_routes.py: each call of dispatch_v2/calls.json is a route of dispatch_v2/routes.json, the
calls of an edit that changes only the API version in each path are refused, and `missing` names each call that an
OpenAPI document does not serve. No test reads a network: the document of the last test is built from routes.json."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path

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

    def test_missing_names_each_call_a_document_does_not_serve(self) -> None:
        table = dispatch_v2_routes.routes()["routes"]
        rows = dispatch_v2_routes.calls()
        # The document loses the route of ST2 (the standup POST) and the updated_from key of SS1's route.
        gone = route_of(next(r for r in rows if r["id"] == "ST2"))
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
        with tempfile.TemporaryDirectory() as tmp:
            runs = []
            for name, routes in (("whole", table), ("part", part)):
                path = Path(tmp, f"{name}.json")
                path.write_text(json.dumps(document(routes)))
                runs.append(subprocess.run([sys.executable, dispatch_v2_routes.__file__, "missing", str(path)],
                                           check=False, capture_output=True, text=True, timeout=60))
        whole, partial = runs
        self.assertEqual((whole.returncode, whole.stdout, whole.stderr), (0, "", ""))
        self.assertEqual((partial.returncode, partial.stderr), (1, ""))
        printed = {line.split(" ", 1)[0]: line for line in partial.stdout.splitlines()}
        self.assertEqual(len(printed), len(partial.stdout.splitlines()), partial.stdout)
        self.assertEqual(sorted(printed), sorted(want))
        for row_id, line in printed.items():
            self.assertIn(want[row_id], line)


if __name__ == "__main__":
    unittest.main()
