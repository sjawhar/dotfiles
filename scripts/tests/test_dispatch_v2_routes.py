#!/usr/bin/env python3
"""scripts/tests/dispatch_v2_routes.py: each call of dispatch_v2/calls.json is a route of dispatch_v2/routes.json, the
old query keys of a prefix-only edit are refused, a read at one cut sends `as_of` only where
the table declares it, each read at one cut uses the members its reader keeps a row by, `missing` names each call that
an OpenAPI document does not serve and what it declares of the reads at one cut, a parameter by `$ref` is resolved or
refused, a split document is assembled as its repository assembles it, and `capture` refuses to run without a full
commit SHA, reads the document at that commit or the one it is given, and reads no Dispatch server. No test reads a
network: each document is built in the test, `capture` fetches from a git repository built in the test, and
DISPATCH_URL names a server on 127.0.0.1 that records each request."""

from __future__ import annotations

import contextlib
import hashlib
import http.server
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path
from typing import Any
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dispatch_v2_routes  # noqa: E402

SERVER = "http://127.0.0.1:8766"
SAMPLES = {"key": "DEMO-3", "id": "00000000-0000-4000-8000-000000000003", "number": "3"}

OLD_ISSUES_ROUTE = {"method": "GET", "path": "/api/v2/issues", "query": ["limit", "offset", "updated_from"]}
OLD_TABLE = {"routes": [
    OLD_ISSUES_ROUTE,
    {"method": "GET", "path": "/api/v2/issues/{key}/events", "query": ["limit", "sort"]},
]}


PREFIX_ONLY = [
    ("/api/v2/issues?updated_since=T", "GET /api/v2/issues declares no query key updated_since"),
    ("/api/v2/issues/K/events?order=desc&limit=1", "GET /api/v2/issues/{key}/events declares no query key order"),
]
CUT = "2026-12-01T05:06:07.123456+00:00"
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


class Recorder(http.server.BaseHTTPRequestHandler):
    """A Dispatch server that `capture` must not read: it records each request in HITS and answers 404."""
    hits: list[str] = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.hits.append(f"GET {self.path}")
        self.send_error(404)


GIVEN_PATHS: dict[str, Any] = {
    "/api/v2/issues": {"get": {"parameters": [{"name": "project", "in": "query"}, {"name": "limit", "in": "query"}]}},
    "/api/v2/issues/{key}/comments": {"parameters": [{"name": "key", "in": "path", "required": True}],
                                      "post": {"parameters": [{"$ref": "#/components/parameters/Session"}]}},
    "/api/v2/_test/reset": {"post": {"parameters": [{"name": "all", "in": "query"}]}}}
GIVEN: dict[str, Any] = {"openapi": "3.1.0", "info": {"title": "given", "version": "0"}, "paths": GIVEN_PATHS,
                         "components": {"parameters": {"Session": {"name": "session", "in": "query"}},
                                        "schemas": {"Note": {"description": "a <b> & c"}}}}
GIVEN_ROUTES = [{"method": "GET", "path": "/api/v2/issues", "query": ["limit", "project"]},
                {"method": "POST", "path": "/api/v2/issues/{key}/comments", "query": ["session"]}]
LATER: dict[str, Any] = {**GIVEN, "paths": {
    **GIVEN_PATHS, "/api/v2/projects": {"get": {"parameters": [{"name": "offset", "in": "query"}]}}}}
LATER_ROUTES = [*GIVEN_ROUTES, {"method": "GET", "path": "/api/v2/projects", "query": ["offset"]}]
COMMIT = "f6e96953" + "0" * 32


def split(document: dict[str, Any], directory: Path) -> Path:
    """DOCUMENT written into DIRECTORY as cybermonklabs/legion splits it: metadata.json, paths/<path>.json and
    components/<section>/<name>.json, each name percent-encoded."""
    sections: dict[str, dict[str, object]] = document.get("components", {})
    paths: dict[str, object] = document["paths"]
    directory.mkdir(parents=True)
    meta = {"openapi": document["openapi"], "info": document["info"], "paths": {},
            "components": dict.fromkeys(sections, {})}
    _ = (directory / "metadata.json").write_text(json.dumps(meta, indent=2) + "\n")
    for place, members in [(Path("paths"), paths), *((Path("components", s), m) for s, m in sections.items())]:
        (directory / place).mkdir(parents=True)
        for name, value in members.items():
            entry = directory / place / f"{urllib.parse.quote(name, safe='')}.json"
            _ = entry.write_text(json.dumps(value, indent=2) + "\n")
    return directory


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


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

    def test_the_old_query_keys_of_a_prefix_only_edit_are_refused(self) -> None:
        with mock.patch.object(dispatch_v2_routes, "routes", return_value=OLD_TABLE):
            for url, reason in PREFIX_ONLY:
                with self.subTest(url=url):
                    with self.assertRaises(dispatch_v2_routes.QueryKeyUnknown) as e:
                        dispatch_v2_routes.check("GET", url)
                    self.assertIn(f"GET {url}: ", str(e.exception))
                    self.assertIn(reason, str(e.exception))

    def test_the_cut_key_is_refused_where_the_table_does_not_declare_it(self) -> None:
        """The old issues route refuses SS1 with `as_of`; a route that declares it serves the same call."""
        row = next(r for r in dispatch_v2_routes.calls() if r["id"] == "SS1")
        self.assertEqual(row["at_cut"], ["as_of"])
        url = f"{filled(row)}&{urllib.parse.urlencode({'as_of': CUT})}"
        with mock.patch.object(dispatch_v2_routes, "routes", return_value=OLD_TABLE):
            with self.assertRaises(dispatch_v2_routes.QueryKeyUnknown) as e:
                dispatch_v2_routes.check("GET", url)
        self.assertEqual((e.exception.route["path"], e.exception.keys), (row["path"], ["as_of"]))
        self.assertIn(f"GET {url}: GET {row['path']} declares no query key as_of", str(e.exception))
        declares = {"routes": [{**OLD_ISSUES_ROUTE, "query": ["as_of", *OLD_ISSUES_ROUTE["query"]]}]}
        cut = dispatch_v2_routes.cut_routes()
        for name, served in (("route declares as_of", declares), ("cut_routes", cut)):
            with self.subTest(table=name), mock.patch.object(dispatch_v2_routes, "routes", return_value=served):
                self.assertEqual(dispatch_v2_routes.check("GET", url)["path"], row["path"])

    def test_cut_routes_adds_as_of_only_where_needed(self) -> None:
        table = dispatch_v2_routes.routes()
        at_cut = {route_of(r) for r in dispatch_v2_routes.calls() if r.get("at_cut")}
        without_cut = [{**r, "query": [k for k in r["query"] if k != "as_of"]} if route_of(r) in at_cut else r
                       for r in table["routes"]]
        want = [{**r, "query": sorted([*r["query"], "as_of"])} if route_of(r) in at_cut else r for r in without_cut]
        self.assertEqual(len(at_cut), 2)
        for name, routes in (("undeclared", without_cut), ("already declared", want)):
            with self.subTest(table=name), mock.patch.object(dispatch_v2_routes, "routes",
                                                             return_value={**table, "routes": routes}):
                self.assertEqual(dispatch_v2_routes.cut_routes(), {**table, "routes": want})

    def test_each_cut_row_uses_its_readers_key(self) -> None:
        """Each `at_cut` row's `uses` holds the members its reader keeps a row by (READ_KEYS), so a later page at the
        cut that leaves one of them out sends the read back to the present instead of merging two rows."""
        def lacking(rows: list[dict]) -> list[str]:
            return [f"{r['id']} lacks {sorted(READ_KEYS[r['path']] - set(r['uses']))}" for r in rows
                    if not READ_KEYS[r["path"]] <= set(r["uses"])]

        rows = [r for r in dispatch_v2_routes.calls() if r.get("at_cut")]
        self.assertEqual({r["path"] for r in rows}, set(READ_KEYS))
        self.assertEqual(lacking(rows), [])
        e2, ss1 = (next(r for r in rows if r["id"] == i) for i in ("E2", "SS1"))
        self.assertEqual(lacking([{**e2, "uses": []}, {**ss1, "uses": [m for m in ss1["uses"] if m != "key"]}]),
                         ["E2 lacks ['key']", "SS1 lacks ['key']"])

    def test_missing_names_each_call_a_document_does_not_serve(self) -> None:
        table = [{**r, "query": [k for k in r["query"] if k != "as_of"]} for r in dispatch_v2_routes.routes()["routes"]]
        rows = dispatch_v2_routes.calls()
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
        want = {r["id"]: f"{r['method']} {r['path']}: no operation" for r in rows if route_of(r) == gone}
        want |= {r["id"]: f"declares no query key {key}" for r in rows if route_of(r) == cut and key in r["query"]}
        ss1_route = route_of(next(r for r in rows if r["id"] == "SS1"))
        added = {ss1_route: "as_of"}
        declares = [{**r, "query": sorted([*r["query"], added[route_of(r)]])} if route_of(r) in added else r
                    for r in table]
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


PROXIES = {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}


class Capture(unittest.TestCase):
    """`capture` with DISPATCH_URL naming a Recorder on 127.0.0.1, a `gh` first on PATH that records each run and
    fails, git kept from the caller's configuration and from every transport but the file one, and routes.json in a
    scratch directory."""

    tmp: Path = Path()
    gh_log: Path = Path()
    routes: Path = Path()

    def setUp(self) -> None:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name)
        (self.tmp / "bin").mkdir()
        self.gh_log = self.tmp / "gh.log"
        gh = self.tmp / "bin" / "gh"
        _ = gh.write_text(f'#!/bin/sh\necho "$*" >> {shlex.quote(str(self.gh_log))}\nexit 1\n')
        gh.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k.lower() not in PROXIES}
        env |= {"PATH": f"{self.tmp / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}",
                "DISPATCH_URL": f"http://127.0.0.1:{server.server_port}/", "no_proxy": "127.0.0.1",
                "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_ALLOW_PROTOCOL": "file",
                "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.com"}
        self.routes = self.tmp / "routes.json"
        for patch in (mock.patch.dict(os.environ, env, clear=True),
                      mock.patch.object(dispatch_v2_routes, "ROUTES", self.routes)):
            _ = patch.start()
            self.addCleanup(patch.stop)

    def capture(self, *args: str) -> tuple[object, str]:
        """main(["capture", *ARGS]): its exit status or what it raised, and what it wrote to stderr. Recorder.hits
        then holds the requests of this call alone."""
        Recorder.hits.clear()
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            try:
                outcome = dispatch_v2_routes.main(["capture", *args])
            except (SystemExit, Exception) as e:
                outcome = e
        return outcome, err.getvalue()

    def assert_read_neither_dispatch_nor_gh(self) -> None:
        self.assertEqual(Recorder.hits, [], "capture read DISPATCH_URL")
        self.assertEqual(self.gh_log.read_text() if self.gh_log.exists() else "", "", "capture ran gh")

    def test_capture_refuses_to_run_without_a_full_commit_sha(self) -> None:
        """capture without --commit, with --document alone, or with a ref name or a short SHA for --commit exits 2
        before it reads anything."""
        document = self.tmp / "dispatch-openapi-v2.json"
        _ = document.write_text(json.dumps(GIVEN))
        required = "the following arguments are required: --commit"
        for args, reason in (((), required), (("--document", str(document)), required),
                             (("--commit", "main"), "'main' is not a full commit SHA"),
                             (("--commit", COMMIT[:8]), f"'{COMMIT[:8]}' is not a full commit SHA"),
                             (("--commit", COMMIT.upper()), "is not a full commit SHA")):
            with self.subTest(args=args):
                outcome, err = self.capture(*args)
                self.assert_read_neither_dispatch_nor_gh()
                self.assertEqual((type(outcome), getattr(outcome, "code", None)), (SystemExit, 2), err)
                self.assertIn(reason, err)
        self.assertFalse(self.routes.exists())

    def test_capture_reads_the_document_at_the_commit(self) -> None:
        """Without --document, capture fetches the commit it names from REPOSITORY and reads its document: assembled
        from the split directory at one commit, the committed file at a later one. It records that commit and the
        document's sha256 and leaves out /api/v2/_test/*."""
        repo = self.tmp / "legion"
        file = repo / dispatch_v2_routes.DOCUMENT
        directory = split(GIVEN, file.with_suffix(""))
        _ = git(repo, "init", "-q")
        _ = git(repo, "config", "uploadpack.allowFilter", "true")
        _ = git(repo, "add", "-A")
        _ = git(repo, "commit", "-q", "-m", "the document, split")
        first = git(repo, "rev-parse", "HEAD"), dispatch_v2_routes.assemble(directory), GIVEN_ROUTES
        _ = git(repo, "rm", "-q", "-r", str(directory))
        file.parent.mkdir(parents=True, exist_ok=True)
        _ = file.write_text(json.dumps(LATER, indent=2) + "\n")
        _ = git(repo, "add", "-A")
        _ = git(repo, "commit", "-q", "-m", "the document, one file")
        later = git(repo, "rev-parse", "HEAD"), file.read_bytes(), LATER_ROUTES
        with mock.patch.object(dispatch_v2_routes, "REPOSITORY", str(repo)):
            for commit, data, want in (first, later):
                with self.subTest(commit=commit):
                    outcome, err = self.capture("--commit", commit)
                    self.assert_read_neither_dispatch_nor_gh()
                    self.assertEqual(outcome, 0, err)
                    self.assertEqual(json.loads(self.routes.read_text()),
                                     {"commit": commit, "document_sha256": hashlib.sha256(data).hexdigest(),
                                      "routes": want})

    def test_capture_reads_the_document_it_is_given(self) -> None:
        """With --document, capture reads the document at that path, a file or a split directory, records the commit
        it names and the document's sha256, and runs no command."""
        file = self.tmp / "dispatch-openapi-v2.json"
        _ = file.write_text(json.dumps(GIVEN, indent=2))
        directory = split(GIVEN, self.tmp / "split")
        for name, path in (("file", file), ("split directory", directory)):
            with self.subTest(name), \
                    mock.patch("subprocess.run", side_effect=AssertionError("capture ran a command")) as run:
                outcome, err = self.capture("--commit", COMMIT, "--document", str(path))
                self.assert_read_neither_dispatch_nor_gh()
                self.assertEqual(outcome, 0, err)
                run.assert_not_called()
                data = file.read_bytes() if path == file else dispatch_v2_routes.assemble(directory)
                self.assertEqual(json.loads(self.routes.read_text()),
                                 {"commit": COMMIT, "document_sha256": hashlib.sha256(data).hexdigest(),
                                  "routes": GIVEN_ROUTES})


ASSEMBLED = "\n".join([
    '{',
    '  "openapi": "3.1.0",',
    '  "info": {',
    '    "title": "Dispatch é",',
    '    "version": "0"',
    '  },',
    '  "paths": {',
    '    "/api/v2/a": {',
    '      "get": {}',
    '    },',
    '    "/api/v2/b": {"post": {"description": "x \\u003c y \\u0026 z \\u003e w"}}',
    '  },',
    '  "components": {',
    '    "schemas": {',
    '      "Note": {"description": "line\\u2028sep"}',
    '    },',
    '    "x-refusal-codes": {}',
    '  }',
    '}',
    '',
])


class Assemble(unittest.TestCase):
    def test_a_split_document_is_assembled_as_its_repository_assembles_it(self) -> None:
        """assemble keeps each entry's text without its trailing white space, sorts paths and components by name,
        indents each level two spaces deeper, writes a section with no entry as {}, and escapes <, > and & and the
        JavaScript line separators. It refuses a file that is not .json and a section that metadata.json does not
        name."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "paths").mkdir()
            (root / "components" / "schemas").mkdir(parents=True)
            _ = (root / "metadata.json").write_text(json.dumps({
                "openapi": "3.1.0", "info": {"title": "Dispatch é", "version": "0"}, "paths": {},
                "components": {"schemas": {}, "x-refusal-codes": {}}}))
            _ = (root / "paths" / "%2Fapi%2Fv2%2Fb.json").write_text('{"post": {"description": "x < y & z > w"}}\n\n')
            _ = (root / "paths" / "%2Fapi%2Fv2%2Fa.json").write_text('{\n  "get": {}\n}\n')
            _ = (root / "components" / "schemas" / "Note.json").write_text('{"description": "line\u2028sep"}',
                                                                           encoding="utf-8")
            self.assertEqual(dispatch_v2_routes.assemble(root).decode(), ASSEMBLED)
            for stray, reason in (("paths/notes.txt", "not a .json file"),
                                  ("components/other/X.json", "of a section that")):
                with self.subTest(stray):
                    (root / stray).parent.mkdir(exist_ok=True)
                    _ = (root / stray).write_text("{}")
                    with self.assertRaises(SystemExit) as e:
                        _ = dispatch_v2_routes.assemble(root)
                    self.assertIn(f"{root / stray}: ", str(e.exception))
                    self.assertIn(reason, str(e.exception))
                    (root / stray).unlink()


if __name__ == "__main__":
    unittest.main()
