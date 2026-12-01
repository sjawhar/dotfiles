#!/usr/bin/env python3
"""Extract Sami's Dispatch events (comments, ask answers, messages) since a timestamp.

Ask answers carry free text and spec comments are where design corrections happen; the
transcript extractor never sees either. Reads every issue of every project, keeps issues
updated at or after --since, pages each one's events, and keeps events by the actor whose id
starts with --actor. Writes JSONL (one event per line; reflect's SKILL.md adds these events to the
week's messages) and a readable transcript in time order with the ask question beside each answer.
D<n> in the transcript is the event's 1-based position in created_at order.

Dispatch's URL and token come from the envoy.json a command reads, resolved as Legion's
envoy-client resolves them for a script (envoyConfigPath("command"), dispatchSettings): the file
ENVOY_CONFIG_FILE names, else a named omp profile's $PI_CODING_AGENT_DIR/envoy.json (OMP_PROFILE
set and not default), else, under Claude Code (CLAUDE_CODE_CHILD_SESSION=1, which Claude Code sets
in every command it runs), $CLAUDE_CONFIG_DIR/envoy.json, else $OPENCODE_CONFIG_DIR/envoy.json,
else ${XDG_CONFIG_HOME:-~/.config}/legion/envoy.json; each must be an absolute path, and an empty
variable counts as unset. A checkout's .envoy/envoy.json is not read. A file that sets
dispatch.enabled to false, or that is not a valid envoy.json, is refused. DISPATCH_URL overrides
the server, which is otherwise the enabled section's dispatch.serverUrl (default
http://localhost:8766). scripts/http-url reads URLs with Bun's own `new URL` and refuses a
configured URL or DISPATCH_URL if bun is not on PATH, naming bun. The token is
DISPATCH_TOKEN_FILE's trimmed contents, else DISPATCH_TOKEN, else dispatch.token, which goes
only to the server written beside it: with DISPATCH_URL naming another origin, the script
refuses. A dispatch.token starting with `!` runs under /bin/sh -c in the configuration file's
directory, for at most 10 s. Its trimmed stdout is the token; neither stream is printed.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, TypedDict, cast

KEEP = {"comment.created", "ask.answered", "message.created", "comment.edited", "ask.created"}
# The largest `limit` of each list the script reads, as production's GET /api/v2 names it (2026-11-30).
PROJECTS_LIMIT = 200
ISSUES_LIMIT = 250
EVENTS_LIMIT = 200
LIST_READS = 3  # the reads of a whole list, at most, when it changes during each (list_rows)
# The codes of Dispatch's HTTP 400 answer to an `as_of` that a list cannot answer (dispatch://INFRA-6278's R7).
CUT_REFUSED = ("AS_OF_NOT_SERVED", "INVALID_AS_OF")
# The members projects() and issues() use from their lists' rows (E2, E3; scripts/tests/dispatch_v2/calls.json's
# `uses`): list_rows keeps a page at a cut that leaves out only other members.
PROJECT_USES = ("key",)
ISSUE_USES = ("key", "updated_at")
# The API root and bearer token, resolved once by main() through dispatch_settings().
BASE_URL = ""
TOKEN = ""
# The server when neither DISPATCH_URL nor dispatch.serverUrl names one, and how long a `!`
# dispatch.token may run: envoy-client's DEFAULT_SERVER_URL and its command limit.
DEFAULT_SERVER_URL = "http://localhost:8766"
COMMAND_TIMEOUT_S = 10
# JavaScript trim() and sendable() in Legion's envoy-client.
JS_WHITESPACE = "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
UNSENDABLE = re.compile(rf"[{re.escape(JS_WHITESPACE)}\x00-\x1f\x7f-\x9f]")
NONBLANK = re.compile(f"[^{re.escape(JS_WHITESPACE)}]")
# envoy-client's schema for each section: every key it knows and the kind of value it takes.
SECTIONS = {
    "dispatch": {"enabled": "boolean", "serverUrl": "http", "token": "string"},
    "envoy": {
        "enabled": "boolean",
        "url": "http",
        "natsUrls": "nonblank_strings",
        "token": "string",
        "natsSeed": "string",
        "natsAuth": "string",
        "inbound": "string",
    },
}
KIND_PROBLEMS = {
    "boolean": "expected a boolean",
    "string": "expected a string",
    "nonblank_strings": "expected an array of strings, none of them empty",
    "http": "must be an http or https URL",
}


def variable(env: dict[str, str], name: str) -> str | None:
    """A variable's value, with an empty one read as unset."""
    return env.get(name) or None


def absolute(name: str, value: str) -> str:
    if not os.path.isabs(value):
        raise ValueError(f"{name} is {value}, which is not an absolute path")
    return value


def envoy_config_path(env: dict[str, str]) -> Path:
    """The envoy.json a command reads (the order in the module docstring)."""
    handed = variable(env, "ENVOY_CONFIG_FILE")
    if handed:
        return Path(absolute("ENVOY_CONFIG_FILE", handed))
    profile = variable(env, "OMP_PROFILE")
    claude_code = env.get("CLAUDE_CODE_CHILD_SESSION") == "1"
    directories = (
        ("PI_CODING_AGENT_DIR", variable(env, "PI_CODING_AGENT_DIR") if profile not in (None, "default") else None),
        ("CLAUDE_CONFIG_DIR", variable(env, "CLAUDE_CONFIG_DIR") if claude_code else None),
        ("OPENCODE_CONFIG_DIR", variable(env, "OPENCODE_CONFIG_DIR")),
    )
    for name, directory in directories:
        if directory:
            return Path(absolute(name, directory)) / "envoy.json"
    xdg = variable(env, "XDG_CONFIG_HOME")
    if xdg:
        return Path(absolute("XDG_CONFIG_HOME", xdg)) / "legion" / "envoy.json"
    return Path(variable(env, "HOME") or Path.home()) / ".config" / "legion" / "envoy.json"


class ParsedURL(TypedDict):
    value: str
    origin: str


def parse_urls(values: dict[str, object], *, trim: bool, env: dict[str, str]) -> dict[str, ParsedURL | None]:
    if not values:
        return {}
    helper = Path(__file__).resolve().parents[5] / "scripts" / "http-url"
    if not helper.exists():
        helper = Path(variable(env, "HOME") or Path.home()) / ".dotfiles" / "scripts" / "http-url"
    try:
        result = subprocess.run(
            [str(helper)],
            input=json.dumps([{"value": value, "trim": trim} for value in values.values()]),
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
    except OSError as error:
        raise ValueError(f"http-url: {error.strerror}") from None
    if result.returncode:
        raise ValueError(result.stderr.partition("\n")[0] or "http-url: could not read URLs")
    parsed = cast(list[ParsedURL | None], json.loads(result.stdout))
    return dict(zip(values, parsed, strict=True))


def fits(value: object, kind: str, url: ParsedURL | None) -> bool:
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "string":
        return isinstance(value, str)
    if kind == "nonblank_strings":
        return isinstance(value, list) and all(
            isinstance(item, str) and NONBLANK.search(item) is not None for item in value
        )
    return url is not None


def file_problem(data: Any, urls: dict[str, ParsedURL | None]) -> str | None:
    """The first thing envoy-client's schema refuses in a parsed envoy.json, or None. `urls` holds
    http-url's reading of each URL key the file has (`dispatch.serverUrl`, `envoy.url`)."""
    if not isinstance(data, dict):
        return "expected a JSON object"
    if "natsUrls" in data:
        return "the top-level natsUrls is not read; move it to envoy.natsUrls"
    if "$schema" in data and not isinstance(data["$schema"], str):
        return "$schema: expected a string"
    for name, shape in SECTIONS.items():
        if name not in data:
            continue
        section = data[name]
        if not isinstance(section, dict):
            return f"{name}: expected an object"
        extra = sorted(key for key in section if key not in shape)
        if extra:
            return f"unrecognized {name} key(s): {', '.join(f'{name}.{key}' for key in extra)}"
        for key, kind in shape.items():
            if key in section and not fits(section[key], kind, urls.get(f"{name}.{key}")):
                return f"{name}.{key}: {KIND_PROBLEMS[kind]}"
    return None


def dispatch_section(path: Path, env: dict[str, str]) -> tuple[dict[str, Any] | None, ParsedURL | None]:
    """The file's dispatch section ({} when it has none) and http-url's reading of
    dispatch.serverUrl; (None, None) when there is no file; or ValueError naming the file
    and what is wrong with it, never the file's text."""
    try:
        raw = path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError):
        return None, None
    except (OSError, UnicodeDecodeError) as error:
        reason = error.strerror if isinstance(error, OSError) else "not UTF-8"
        raise ValueError(f"{path}: could not be read ({reason})") from None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValueError(f"{path}: invalid JSON (line {error.lineno} column {error.colno})") from None
    values: dict[str, object] = {}
    if isinstance(data, dict):
        sections = cast(dict[str, object], data)
        for name, shape in SECTIONS.items():
            section = sections.get(name)
            if not isinstance(section, dict):
                continue
            fields = cast(dict[str, object], section)
            for key, kind in shape.items():
                if kind == "http" and key in fields:
                    values[f"{name}.{key}"] = fields[key]
    urls = parse_urls(values, trim=True, env=env)
    problem = file_problem(data, urls)
    if problem:
        raise ValueError(f"{path}: {problem}")
    dispatch = cast(dict[str, Any], data.get("dispatch", {}))
    return dispatch, urls.get("dispatch.serverUrl")


def trimmed(value: str) -> str:
    return value.strip(JS_WHITESPACE)


def secret_file_value(name: str, path: str) -> str:
    """The trimmed contents of a secret file, or ValueError naming only the variable."""
    try:
        value = trimmed(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        raise ValueError(f"{name} names a file that could not be read") from None
    if not value:
        raise ValueError(f"{name} names a file that is empty")
    if UNSENDABLE.search(value):
        raise ValueError(f"{name} names a file that holds whitespace or a control character")
    return value


def command_value(command: str, field: str, path: Path, env: dict[str, str]) -> str:
    """Run a `!` field under /bin/sh -c in the file's directory, in its own session.
    Stdout goes to a private file, so a background process cannot hold the script up.
    The process group is killed if the command exceeds COMMAND_TIMEOUT_S seconds.
    The exit status decides whether to use the trimmed stdout. A failure names the
    field and the file but does not show either stream."""
    with tempfile.TemporaryFile() as out:
        try:
            process = subprocess.Popen(
                ["/bin/sh", "-c", command],
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.DEVNULL,
                cwd=os.path.dirname(os.path.abspath(path)),
                env=env,
                start_new_session=True,
            )
        except OSError as error:
            raise ValueError(f"{path}: {field}'s command could not start ({error.strerror})") from None
        try:
            status = process.wait(timeout=COMMAND_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            raise ValueError(f"{path}: {field}'s command did not finish within {COMMAND_TIMEOUT_S} s") from None
        if status != 0:
            how = signal.Signals(-status).name if status < 0 else f"status {status}"
            raise ValueError(f"{path}: {field}'s command exited with {how}")
        out.seek(0)
        value = trimmed(out.read().decode("utf-8", errors="replace"))
    if not value:
        raise ValueError(f"{path}: {field}'s command printed nothing")
    if UNSENDABLE.search(value):
        raise ValueError(f"{path}: {field}'s command printed more than one line, or whitespace inside its value")
    return value


def dispatch_settings(env: dict[str, str]) -> tuple[str, str]:
    """The API root and bearer token, or ValueError naming what is missing or refused."""
    path = envoy_config_path(env)
    section, server = dispatch_section(path, env)
    named_url = variable(env, "DISPATCH_URL")
    own = section or {}
    named: ParsedURL | None = None
    if own.get("enabled") is False:
        raise ValueError(f"{path} sets dispatch.enabled to false: Dispatch is off")
    if named_url:
        named = parse_urls({"DISPATCH_URL": named_url}, trim=False, env=env)["DISPATCH_URL"]
        if named is None:
            raise ValueError("DISPATCH_URL must be an http or https URL")
        url = named["value"]
    elif own.get("enabled") is True:
        url = server["value"] if server is not None else DEFAULT_SERVER_URL
    elif section is None:
        raise ValueError(f"no envoy.json at {path}, and DISPATCH_URL is not set: Dispatch is off")
    else:
        raise ValueError(f"{path} has no dispatch section with enabled true, and DISPATCH_URL is not set: Dispatch is off")
    pointer, plain = variable(env, "DISPATCH_TOKEN_FILE"), variable(env, "DISPATCH_TOKEN")
    if pointer:
        token = secret_file_value("DISPATCH_TOKEN_FILE", pointer)
    elif plain:
        if UNSENDABLE.search(plain):
            raise ValueError("DISPATCH_TOKEN holds whitespace or a control character")
        token = plain
    elif "token" in own:
        server_origin = server["origin"] if server is not None else DEFAULT_SERVER_URL
        if named is not None and named["origin"] != server_origin:
            raise ValueError(
                f"DISPATCH_URL names {named['origin']}, but {path}'s dispatch.token is for {server_origin}; "
                "set DISPATCH_TOKEN or DISPATCH_TOKEN_FILE for it"
            )
        token = own["token"]
        if token.startswith("!"):
            token = command_value(token[1:], "dispatch.token", path, env)
        elif UNSENDABLE.search(token):
            raise ValueError(f"{path}: dispatch.token holds whitespace or a control character")
        elif not token:
            raise ValueError(f"{path}: dispatch.token must be a non-empty bearer token")
    else:
        raise ValueError(f"no Dispatch token: set DISPATCH_TOKEN or DISPATCH_TOKEN_FILE, or dispatch.token in {path}")
    return url.rstrip("/") + "/api/v2", token


def get(path: str):
    return answer(path)[0]


def answer(path: str):
    """The JSON answer to GET PATH, and its headers."""
    req = urllib.request.Request(f"{BASE_URL}{path}", headers={"Authorization": f"Bearer {TOKEN}"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read()), resp.headers


def leaves_out_used(absent: str | None, uses: tuple[str, ...] | None) -> bool:
    """Whether a page's `Dispatch-As-Of-Absent` header ABSENT names a member the caller uses. It holds JSON pointers
    into the answer, comma-separated, in which a segment `*` stands for every member of an array
    (dispatch://INFRA-6278's R7): one under /items/<row>/, where <row> is `*` or a row's index, names the row member of
    its next segment (unescaped), which counts where USES holds it; any other value (/total, a pointer with no member
    after the row), and every pointer where USES is None, counts as used."""
    if not absent:
        return False
    for pointer in absent.split(","):
        parts = pointer.strip().split("/")
        row = len(parts) >= 4 and parts[:2] == ["", "items"] and (parts[2] == "*" or parts[2].isdigit()) and parts[3]
        if uses is None or not row or parts[3].replace("~1", "/").replace("~0", "~") in uses:
            return True
    return False


def refused_cut(e: urllib.error.HTTPError) -> bool:
    """Whether E is Dispatch's HTTP 400 for an `as_of` that the list cannot answer: a code of CUT_REFUSED, or
    QUERY_KEY_UNKNOWN naming `as_of` in its `key`, which a pod of the release before answers during a rolling
    release."""
    if e.code != 400:
        return False
    try:
        body = json.loads(e.read())
    except ValueError:
        return False
    if not isinstance(body, dict):
        return False
    return body.get("code") in CUT_REFUSED or (body.get("code") == "QUERY_KEY_UNKNOWN" and body.get("key") == "as_of")


def list_rows(path: str, query: dict[str, str], limit: int, uses: tuple[str, ...] | None = None) -> list[dict]:
    """Every row of the Dispatch list at PATH, read at one cut, of which the caller uses USES (None: every member). A
    read of the list reads its first page at the present; where that answer names an instant in its `Dispatch-As-Of`
    header, every later page of the read sends it as `as_of`, and where it names none, no page sends `as_of`. Pages of
    LIMIT rows are read from offset 0 until a page is shorter than LIMIT or the offset reaches the newest page's
    `total`. A row is kept once, by its `key`. The list can change while it is read: when a key repeats, the rows kept
    differ in number from the last page's `total`, or a later page's `total` differs from the first page's, the whole
    list is read again. When a later page names a member of USES that its cut leaves out (`Dispatch-As-Of-Absent`,
    leaves_out_used) or its `as_of` is refused (HTTP 400, CUT_REFUSED, or QUERY_KEY_UNKNOWN naming `as_of`;
    refused_cut), the whole list is read again at the present, with no `as_of` on any page of that read or a later
    one; a page that leaves out only other members is kept. After LIST_READS reads in all, a RuntimeError names PATH,
    `total` and the count of distinct keys."""
    at_cut = True
    for _ in range(LIST_READS):
        rows: dict[str, dict] = {}
        changed, cut, offset = False, None, 0
        while True:
            page_query = {**query, "limit": limit, "offset": offset}
            if cut:
                page_query["as_of"] = cut
            try:
                page, headers = answer(f"{path}?{urllib.parse.urlencode(page_query)}")
            except urllib.error.HTTPError as e:
                if not (cut and refused_cut(e)):
                    raise
                at_cut, changed = False, True
                break
            if offset == 0:
                first = page["total"]
                cut = headers.get("Dispatch-As-Of") if at_cut else None
            elif cut and leaves_out_used(headers.get("Dispatch-As-Of-Absent"), uses):
                at_cut, changed = False, True
                break
            total = page["total"]
            changed = changed or total != first
            for row in page["items"]:
                if row["key"] in rows:
                    changed = True
                else:
                    rows[row["key"]] = row
            offset += len(page["items"])
            if len(page["items"]) < limit or offset >= total:
                break
        if not changed and len(rows) == total:
            return list(rows.values())
    raise RuntimeError(f"GET {path}: none of {LIST_READS} reads held each row once: total {total}, "
                       f"{len(rows)} distinct keys")


def projects() -> list[str]:
    return [p["key"] for p in list_rows("/projects", {}, PROJECTS_LIMIT, PROJECT_USES)]


def issues(project: str, since: str) -> list[str]:
    rows = list_rows("/issues", {"project": project}, ISSUES_LIMIT, ISSUE_USES)
    return [r["key"] for r in rows if (r.get("updated_at") or "") >= since]


def events(key: str) -> list[dict]:
    """Every event of the issue, oldest first: pages of EVENTS_LIMIT events after a seq, from 0 and then the last
    event's, read until a page is short or holds all of its own `total`, which counts the events after its `after`."""
    out, cursor = [], 0
    while True:
        q = f"limit={EVENTS_LIMIT}&after={cursor}"
        page = get(f"/issues/{key}/events?{q}")
        items = page["items"]
        out += items
        if len(items) < EVENTS_LIMIT or len(items) >= page["total"]:
            return out
        cursor = items[-1]["seq"]


def render(e: dict) -> str:
    p = e.get("payload") or {}
    if e["type"] == "ask.answered":
        a = p.get("answer") or {}
        q = p.get("question") or ""
        picked = ", ".join(a.get("selected") or [])
        return f"ASK: {q}\nPICKED: {picked}\nTEXT: {a.get('text') or ''}"
    body = p.get("body") or p.get("text") or ""
    quote = (p.get("anchor") or {}).get("quote") if isinstance(p.get("anchor"), dict) else None
    ask_q = p.get("ask_question")
    head = f"ON ASK: {ask_q}\n" if ask_q else (f"ON QUOTE: {quote}\n" if quote else "")
    return head + body


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--since", required=True, help="ISO timestamp, e.g. 2026-09-20T17:00:00Z")
    ap.add_argument("--out", required=True, help="JSONL output")
    ap.add_argument("--text", required=True, help="readable transcript output")
    ap.add_argument("--actor", default="sami@", help="keep events whose actor id starts with this")
    args = ap.parse_args()
    global BASE_URL, TOKEN
    try:
        BASE_URL, TOKEN = dispatch_settings(dict(os.environ))
    except ValueError as error:
        sys.exit(f"extract-dispatch-human: {error}")

    keys: list[str] = []
    for project in projects():
        keys += issues(project, args.since)
    with ThreadPoolExecutor(16) as pool:
        all_events = [e for evs in pool.map(events, keys) for e in evs]
    human = sorted(
        (e for e in all_events
         if (e.get("actor") or {}).get("kind") == "user"
         and (e.get("actor") or {}).get("id", "").startswith(args.actor)
         and e["type"] in KEEP and e["created_at"] >= args.since),
        key=lambda e: e["created_at"],
    )
    with open(args.out, "w") as f:
        for e in human:
            f.write(json.dumps(e) + "\n")
    with open(args.text, "w") as f:
        for n, e in enumerate(human, 1):
            f.write(f"--- D{n} {e['created_at'][:16]} {e['issue_key']} {e['type']}\n{render(e)}\n\n")
    print(f"{len(keys)} issues updated since {args.since}; {len(all_events)} events; {len(human)} kept")


if __name__ == "__main__":
    main()
