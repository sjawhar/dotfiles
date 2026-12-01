"""The page's two outside services, read with the machine's Envoy config (~/.config/legion/envoy.json):
Dispatch's REST API, /api/v2 (issues, scoreboard files, open asks, live sessions), and the Envoy hub (a note to a
lead)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from email.message import Message
from functools import partial
from pathlib import Path

ENVOY_CONFIG = Path(os.environ.get("ENVOY_CONFIG_FILE", Path.home() / ".config" / "legion" / "envoy.json"))
V2 = "/api/v2"
# The largest `limit` each list route takes, as production's GET /api/v2 names it (2026-11-30): 250 for the issues
# list, 200 for every other list the dashboard reads.
MAX_LIMIT = {"issues": 250}
LIST_LIMIT = 200
READS = 3  # the reads of a whole list, at most, when it changes during each (`read_pages`)
IN_FLIGHT = 4  # the later pages of a whole list read at the same time, at most (`read_pages`)
# The codes of Dispatch's HTTP 400 answer to an `as_of` that a list cannot answer (dispatch://INFRA-6278's R7).
CUT_REFUSED = frozenset({"AS_OF_NOT_SERVED", "INVALID_AS_OF"})
# The members that the callers of each Dispatch list read below use from its rows, as scripts/tests/dispatch_v2/
# calls.json names them beside the read's rows (`uses`): a page at a cut that leaves out only other members is kept
# (`read_pages`). The projects: collect.py and dispatch-check (S1, D15-S1). The stream issues: collect.py,
# dispatch-check's streams and lead-times (S3, D15-S3, L5). A versions list: collect.py's scoreboard (S7). The open asks
# (S5): collect.py's order of them and the issues it reads for them, and model.py's asks waiting on Sami. The live
# sessions (S6): collect.py's key, and the session title and activity model.py and plan_issues.py show. The page keeps
# these rows in its snapshot, so a row kept from a page at a cut lacks only members that nothing reads.
PROJECT_USES = ("key", "name")
STREAM_ISSUE_USES = ("assignee", "claim", "key", "project", "title")
VERSION_USES = ("created_at", "number")
ASK_USES = ("created_at", "id", "issue_key", "question", "waiting_on")
AGENT_USES = ("last_activity", "session_id", "title")


class SourceError(RuntimeError):
    """A failed read of an outside service. STATUS, CODE and KEY: the HTTP status, and the `code` and `key` members of
    the JSON body, of an answer that refused the request, else None (`key` names the query key a QUERY_KEY_UNKNOWN
    refuses)."""

    def __init__(self, message: str, status: int | None = None, code: str | None = None,
                 key: str | None = None) -> None:
        super().__init__(message)
        self.status, self.code, self.key = status, code, key


class Page(dict):
    """A JSON object Dispatch answered, with `cut`: the instant its `Dispatch-As-Of` header named, or None; and `absent`:
    the members its `Dispatch-As-Of-Absent` header named, which the answer at that cut leaves out, or None. The open-ask
    list's `as_of` member is another thing, and stays a member."""

    def __init__(self, members: dict, cut: str | None = None, absent: str | None = None) -> None:
        super().__init__(members)
        self.cut, self.absent = cut, absent


def _identity(row: dict):
    """What makes a list row the same row on two pages: a reference's node, source event, the block of the target it
    references (none when it references the target itself: one node can reference several blocks of the target), and
    its edge's kind and direction (two edges of one node and event that differ only in kind are two rows), else the
    first of key, session_id, id, number and seq it carries."""
    if isinstance(row.get("node"), dict) and "source_seq" in row:
        return ("reference", row["node"].get("kind"), row["node"].get("id"), row["source_seq"],
                (row.get("block") or {}).get("id"), row.get("kind"), row.get("direction"))
    return next(((k, row[k]) for k in ("key", "session_id", "id", "number", "seq") if k in row), None)


def _leaves_out_used(absent: str | None, uses: Collection[str] | None) -> bool:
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


def _list_page(get_page: Callable[[str, dict], dict], path: str, query: dict) -> dict:
    page = get_page(path, query)
    if not isinstance(page, dict) or not isinstance(page.get("items"), list) or not isinstance(page.get("total"), int):
        raise SourceError(f"GET {path} (offset {query['offset']}): not a list page of items and total")
    return page


def _later_page(get_page: Callable[[str, dict], dict], path: str, query: dict) -> dict | None:
    """A later page of a whole-list read, or None when Dispatch refused the cut it sends (`as_of`): HTTP 400 with a code
    of CUT_REFUSED, or QUERY_KEY_UNKNOWN naming `as_of`, which a pod of the release before answers during a rolling
    release."""
    try:
        return _list_page(get_page, path, query)
    except SourceError as e:
        refused = e.code in CUT_REFUSED or (e.code == "QUERY_KEY_UNKNOWN" and e.key == "as_of")
        if "as_of" in query and e.status == 400 and refused:
            return None
        raise


def read_pages(get_page: Callable[[str, dict], dict], path: str, query: dict,
               uses: Collection[str] | None = None) -> list[tuple[dict, dict]]:
    """Every row of the v2 list at PATH, in offset order, each with the page that held it (its envelope: `total`, and
    `as_of` on the open-ask list). GET_PAGE(path, query) reads one page. USES names the members the caller uses from the
    rows (None: every member). A read of the list reads its first page at the present, at the route's largest limit,
    then every later page up to the first page's `total` at the same time, IN_FLIGHT at most. Where the first page
    names an instant in its `Dispatch-As-Of` header (a Page's `cut`), every later page sends it as `as_of`, so the pages
    are of one cut; where it names none, no page sends `as_of`. A row is kept once, by its identity (`_identity`). The
    list can change while it is read: when an identity repeats, the rows kept differ in number from the last page's
    `total`, or a later page's `total` differs from the first page's, the whole list is read again. When a later page
    names a member of USES that its cut leaves out (`Dispatch-As-Of-Absent`, a Page's `absent`; `_leaves_out_used`), or
    its `as_of` is refused (HTTP 400, CUT_REFUSED, or QUERY_KEY_UNKNOWN naming `as_of`), the whole list is read again
    at the present, with no `as_of` on any page of that read or a later one; a page that leaves out only other members
    is kept. After READS reads in all, a SourceError names PATH, `total` and the count of distinct keys. A page that
    cannot be read otherwise fails the whole list: its SourceError is raised."""
    limit = MAX_LIMIT.get(path.removeprefix(V2 + "/"), LIST_LIMIT)
    at_cut = True
    for _ in range(READS):
        first = _list_page(get_page, path, {**query, "limit": limit, "offset": 0})
        cut = getattr(first, "cut", None) if at_cut else None
        later = {**query, "limit": limit, **({"as_of": cut} if cut else {})}
        pages: list[dict | None] = [first]
        if len(first["items"]) >= limit and first["total"] > limit:
            with ThreadPoolExecutor(IN_FLIGHT) as pool:
                pages += pool.map(partial(_later_page, get_page, path),
                                  [{**later, "offset": offset} for offset in range(limit, first["total"], limit)])
        rows: list[tuple[dict, dict]] = []
        seen: set = set()
        repeated = False
        for page in pages:
            for row in page["items"] if page is not None else ():
                ident = _identity(row) if isinstance(row, dict) else None
                if ident is not None and ident in seen:
                    repeated = True
                    continue
                seen.add(ident)
                rows.append((row, page))
        total = next(p for p in reversed(pages) if p is not None)["total"]
        if cut and any(p is None or _leaves_out_used(getattr(p, "absent", None), uses) for p in pages[1:]):
            at_cut = False
        elif not repeated and len(rows) == total and all(p["total"] == first["total"] for p in pages):
            return rows
    raise SourceError(f"GET {path}: none of {READS} reads held each row once: total {total}, {len(rows)} distinct keys")


def _when(s) -> datetime:
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)


def sort_asks(asks: list[dict], resolved: dict[str, int | None]) -> list[dict]:
    """Open asks in the order the earlier API version gave them (dispatch://INFRA-4077 plan, decision 3): the resolved
    priority of the ask's issue (RESOLVED, by issue key), unset last, then `created_at`, then `id`. No v2 `sort`
    value gives that order: v2 sorts by the ask's own priority. An ask on a project document has no issue and sorts
    with the unset ones."""
    def rank(a: dict):
        p = resolved.get(a.get("issue_key") or "")
        return p is None, p if p is not None else 0, _when(a.get("created_at")), str(a.get("id") or "")
    return sorted(asks, key=rank)


def _config() -> dict:
    return json.loads(ENVOY_CONFIG.read_text())


def _open(req: urllib.request.Request, timeout: float) -> bytes:
    return _read(req, timeout)[0]


def _read(req: urllib.request.Request, timeout: float) -> tuple[bytes, Message]:
    """The body and the headers of the answer to REQ; a request that fails is a SourceError, with the status and the
    body's `code` and `key` of an answer that refused it."""
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read(), r.headers
    except urllib.error.HTTPError as e:
        raw = e.read()
        body = raw[:300].decode(errors="replace")
        raise SourceError(f"{req.get_method()} {req.full_url}: HTTP {e.code}: {body}", e.code, *_refusal(raw)) from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise SourceError(f"{req.get_method()} {req.full_url}: {e}") from e


def _refusal(body: bytes) -> tuple[str | None, str | None]:
    """The `code` and `key` members of an error answer's JSON body, each None where it has none."""
    try:
        got = json.loads(body)
    except ValueError:
        return None, None
    return (got.get("code"), got.get("key")) if isinstance(got, dict) else (None, None)


class Dispatch:
    def __init__(self, timeout: float = 30) -> None:
        cfg = _config()["dispatch"]
        self.server = cfg["serverUrl"].rstrip("/")
        self._token = cfg["token"]
        self.timeout = timeout

    def get(self, path: str):
        """The JSON answer at PATH; an object comes as a Page, whose `cut` and `absent` are its `Dispatch-As-Of` and
        `Dispatch-As-Of-Absent` headers, or None."""
        req = urllib.request.Request(f"{self.server}{path}", headers={"Authorization": f"Bearer {self._token}"})
        body, headers = _read(req, self.timeout)
        got = json.loads(body)
        if not isinstance(got, dict):
            return got
        return Page(got, headers.get("Dispatch-As-Of"), headers.get("Dispatch-As-Of-Absent"))

    def open(self, path: str, timeout: float = 600):
        """The raw response, to stream a large file; the caller closes it (use it as a context manager)."""
        req = urllib.request.Request(f"{self.server}{path}", headers={"Authorization": f"Bearer {self._token}"})
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            raise SourceError(f"GET {req.full_url}: HTTP {e.code}: {e.read()[:300].decode(errors='replace')}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise SourceError(f"GET {req.full_url}: {e}") from e

    def rows(self, path: str, *, uses: Collection[str] | None = None, **query) -> list[dict]:
        """Every row of the v2 list at PATH, filtered by QUERY, of which the caller uses USES (`read_pages`)."""
        return [row for row, _ in read_pages(self._page, path, query, uses)]

    def _page(self, path: str, query: dict) -> dict:
        return self.get(f"{path}?{urllib.parse.urlencode(query)}")

    def projects(self) -> list[dict]:
        return self.rows(f"{V2}/projects", uses=PROJECT_USES)

    def issue(self, key: str, include: tuple[str, ...] = ()) -> dict:
        """The issue item; INCLUDE names the members the default answer leaves out (`reach`)."""
        path = f"{V2}/issues/{urllib.parse.quote(key)}"
        return self._page(path, {"include": ",".join(include)}) if include else self.get(path)

    def stream_issues(self) -> list[dict]:
        """Every open issue labelled `stream`, in any project."""
        return self.rows(f"{V2}/issues", uses=STREAM_ISSUE_USES, label="stream", open="true")

    def versions(self, artifact_id: str) -> list[dict]:
        """The artifact's versions, oldest first ({number, created_at, size, sha256})."""
        return self.rows(f"{V2}/artifacts/{urllib.parse.quote(artifact_id)}/versions", uses=VERSION_USES)

    def newest_version(self, artifact_id: str) -> dict | None:
        """The artifact's newest version ({number, created_at, size, sha256}), or None when it has none."""
        items = self._page(f"{V2}/artifacts/{urllib.parse.quote(artifact_id)}/versions",
                           {"sort": "-number", "limit": 1})["items"]
        return items[0] if items else None

    def file_version(self, artifact_id: str, number: int):
        """One version of an uploaded file, parsed as JSON."""
        return self.get(f"{V2}/artifacts/{urllib.parse.quote(artifact_id)}/versions/{number}")

    def open_asks(self, project: str) -> list[dict]:
        """The project's open asks, in the list's own order: `sort_asks` puts them in the order the page shows."""
        return self.rows(f"{V2}/asks", uses=ASK_USES, state="open", project=project)

    def agents(self) -> list[dict]:
        return self.rows(f"{V2}/agents", uses=AGENT_USES)


def envoy_send(session_id: str, message: str, idempotency_key: str, timeout: float = 20,
               source: str = "human") -> dict:
    """Send `message` to `session_id`; the hub's envelope. Its `recipient` is set when the hub routed it to a live
    subscriber of that session. A retry with the same key is one message. `source` is who the message is from:
    `human` is Sami himself, which agents act on as his own words, and `agent` is this program (the dispatch-check
    re-drive, which carries his answer but is not him)."""
    hub = _config()["envoy"]["url"].rstrip("/")
    body = {
        "source": source,
        "target_session": session_id,
        "message": message,
        "idempotency_key": idempotency_key,
        "urgency": "med",
        "expects_reply": "optional",
    }
    req = urllib.request.Request(
        f"{hub}/v1/messages/send",
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    return json.loads(_open(req, timeout))


def envoy_sessions(timeout: float = 20) -> list[dict]:
    """Every session the hub knows, with its `topics`. Used to tell who already receives a Dispatch issue's
    messages by subscription, so the standup room does not hand the same line to a lead twice."""
    hub = _config()["envoy"]["url"].rstrip("/")
    req = urllib.request.Request(f"{hub}/v1/sessions", method="GET")
    got = json.loads(_open(req, timeout))
    return got if isinstance(got, list) else got.get("sessions") or []


def envoy_role(role: str, timeout: float = 20) -> dict | None:
    """The hub's record of ROLE (`holder` is the session that holds it, `title` that session's title), or None when
    nobody holds it (the hub answers 404). The re-drive names a Legion controller by it."""
    hub = _config()["envoy"]["url"].rstrip("/")
    req = urllib.request.Request(f"{hub}/v1/roles/{urllib.parse.quote(role, safe='')}", method="GET")
    try:
        got = json.loads(_open(req, timeout))
    except SourceError as e:
        if isinstance(e.__cause__, urllib.error.HTTPError) and e.__cause__.code == 404:
            return None
        raise
    return got if isinstance(got, dict) and got.get("holder") else None
