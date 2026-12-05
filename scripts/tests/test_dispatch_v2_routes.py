#!/usr/bin/env python3
"""scripts/tests/dispatch_v2_routes.py: each call of dispatch_v2/calls.json is a route of dispatch_v2/routes.json, the
calls of an edit that changes only the API version in each path are refused, a read at one cut sends `as_of` only where
the table declares it, the agents rows send `after` only where the table declares it, each read at one cut uses the
members its reader keeps a row by, and `missing` names each call that an OpenAPI document does not serve and what it
declares of the reads at one cut. No test reads a network: each document is built from routes.json."""

from __future__ import annotations

import copy
import json
import re
import subprocess
import sys
import tempfile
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
AGENTS = ("GET", dispatch_v2_routes.AGENTS)
# Each agents read, by its row id: the page's (S6) and dispatch-check's (D2).
AGENTS_READS = ("S6", "D2")
# The members by which the reader of each list read at one cut keeps a row once, by the list's route: an issue's or a
# project's `key`, an ask's or a message's `id`, an agent's `session_id`, a version's `number`, and a reference's edge
# (chief-dashboard's `sources._identity`; `api_list` and `list_rows` key the issues and projects lists by `key`).
READ_KEYS = {
    "/api/v2/projects": {"key"},
    "/api/v2/issues": {"key"},
    "/api/v2/asks": {"id"},
    "/api/v2/issues/{key}/messages": {"id"},
    "/api/v2/agents": {"session_id"},
    "/api/v2/artifacts/{id}/versions": {"number"},
    "/api/v2/references": {"block", "direction", "kind", "node", "source_seq"},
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
        offset, check refuses a call of S3 with it, as production answers 400 QUERY_KEY_UNKNOWN; on a copy of the table
        that declares it on S3's route, and on cut_routes, the same call is served."""
        table = dispatch_v2_routes.routes()
        row = next(r for r in dispatch_v2_routes.calls() if r["id"] == "S3")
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
        self.assertEqual(len(at_cut), 7)  # projects, issues, asks, agents, versions, messages, references

    def test_the_agents_rows_send_after_where_the_table_declares_it(self) -> None:
        """The agents reads (S6, D2) read by session id, each later page with `after`, exactly where routes.json
        declares `after` on GET /api/v2/agents (plan W7d): calls.json then holds a later-page row of each with `after`,
        and else holds none. So a capture that adds `after` fails this test until the reads switch."""
        def out_of_step(table: dict) -> list[str]:
            (route,) = [r for r in table["routes"] if route_of(r) == AGENTS]
            declared = "after" in route["query"]
            problems = []
            for read in AGENTS_READS:
                rows = [r for r in dispatch_v2_routes.calls() if route_of(r) == AGENTS
                        and (r["id"] == read or r["id"].startswith(f"{read}-"))]
                self.assertTrue(rows, f"calls.json holds no row of {read} on {AGENTS}")
                if declared != any("after" in r["query"] for r in rows):
                    problems.append(f"{read}: routes.json {'declares' if declared else 'does not declare'} after on "
                                    f"GET {AGENTS[1]}, and calls.json holds {'no' if declared else 'a'} later-page "
                                    "row of it with after")
            return problems

        table = dispatch_v2_routes.routes()
        self.assertEqual(out_of_step(table), [])
        # The control: a capture that adds `after` to the agents route names both reads.
        captured = copy.deepcopy(table)
        for route in captured["routes"]:
            if route_of(route) == AGENTS:
                route["query"] = sorted({*route["query"], "after"})
        self.assertEqual([p.split(":", 1)[0] for p in out_of_step(captured)], list(AGENTS_READS))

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
        s1, d12 = (next(r for r in rows if r["id"] == i) for i in ("S1", "D12"))
        self.assertEqual(lacking([{**s1, "uses": ["name"]}, {**d12, "uses": [m for m in d12["uses"] if m != "kind"]}]),
                         ["S1 lacks ['key']", "D12 lacks ['kind']"])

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
        # A third document serves every row and declares `as_of` on S3's route and `after` on the agents route, which
        # routes.json declares on neither.
        s3_route = route_of(next(r for r in rows if r["id"] == "S3"))
        added = {s3_route: "as_of", AGENTS: "after"}
        self.assertEqual([r for r in table if route_of(r) in added and added[route_of(r)] in r["query"]], [])
        declares = [{**r, "query": sorted([*r["query"], added[route_of(r)]])} if route_of(r) in added else r
                    for r in table]
        # After those lines, whatever the document serves, `missing` prints whether it declares `as_of` on the route of
        # each of the 18 reads by offset, then whether it declares `after` on the agents route, and they do not change
        # its exit status.
        by_offset = [r for r in rows if "offset" in r["query"]]
        self.assertEqual(len(by_offset), 18)
        self.assertEqual([r["id"] for r in rows if r.get("at_cut") == ["as_of"]], [r["id"] for r in by_offset])
        self.assertEqual([r["id"] for r in rows if r.get("uses")], [r["id"] for r in by_offset])
        undeclared = [f"{r['id']} as_of not declared" for r in by_offset] + ["agents after not declared"]
        declared = [f"{r['id']} as_of {'declared' if route_of(r) == s3_route else 'not declared'}" for r in by_offset]
        declared.append("agents after declared")
        self.assertIn("S3 as_of declared", declared)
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


if __name__ == "__main__":
    unittest.main()
