"""The page's two outside services, read with the machine's Envoy config (~/.config/legion/envoy.json):
Dispatch's REST API, /api/v2 (issues, scoreboard files, open asks, live sessions), and the Envoy hub (a note to a
lead)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

ENVOY_CONFIG = Path(os.environ.get("ENVOY_CONFIG_FILE", Path.home() / ".config" / "legion" / "envoy.json"))
V2 = "/api/v2"
# The largest `limit` each list route takes, as production's GET /api/v2 names it (2026-11-30): 250 for the issues
# list, 200 for every other list the dashboard reads.
MAX_LIMIT = {"issues": 250}
LIST_LIMIT = 200


class SourceError(RuntimeError):
    pass


def _identity(row: dict):
    """What makes a list row the same row on two pages: a reference's node and source event, else the first of key,
    session_id, id, number and seq it carries."""
    if isinstance(row.get("node"), dict) and "source_seq" in row:
        return "reference", row["node"].get("kind"), row["node"].get("id"), row["source_seq"]
    return next(((k, row[k]) for k in ("key", "session_id", "id", "number", "seq") if k in row), None)


def read_pages(get_page: Callable[[str, dict], dict], path: str, query: dict) -> list[tuple[dict, dict]]:
    """Every row of the v2 list at PATH, each with the page that held it (its envelope: `total`, and `as_of` on the
    open-ask list). GET_PAGE(path, query) reads one page. Pages are read at the route's largest limit from offset 0
    until the rows held reach the newest page's `total` or a page is shorter than its limit. A row can move from one
    page to the next while they are read, so a row is kept once, by its identity (`_identity`). A page that cannot be
    read fails the whole list: its SourceError is raised."""
    limit = MAX_LIMIT.get(path.removeprefix(V2 + "/"), LIST_LIMIT)
    rows: list[tuple[dict, dict]] = []
    seen: set = set()
    offset = 0
    while True:
        page = get_page(path, {**query, "limit": limit, "offset": offset})
        items = page.get("items") if isinstance(page, dict) else None
        if not isinstance(items, list) or not isinstance(page.get("total"), int):
            raise SourceError(f"GET {path} (offset {offset}): not a list page of items and total")
        for row in items:
            ident = _identity(row) if isinstance(row, dict) else None
            if ident is None or ident not in seen:
                seen.add(ident)
                rows.append((row, page))
        offset += len(items)
        if len(items) < limit or len(rows) >= page["total"]:
            return rows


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
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        body = e.read()[:300].decode(errors="replace")
        raise SourceError(f"{req.get_method()} {req.full_url}: HTTP {e.code}: {body}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise SourceError(f"{req.get_method()} {req.full_url}: {e}") from e


class Dispatch:
    def __init__(self, timeout: float = 30) -> None:
        cfg = _config()["dispatch"]
        self.server = cfg["serverUrl"].rstrip("/")
        self._token = cfg["token"]
        self.timeout = timeout

    def get(self, path: str):
        req = urllib.request.Request(f"{self.server}{path}", headers={"Authorization": f"Bearer {self._token}"})
        return json.loads(_open(req, self.timeout))

    def open(self, path: str, timeout: float = 600):
        """The raw response, to stream a large file; the caller closes it (use it as a context manager)."""
        req = urllib.request.Request(f"{self.server}{path}", headers={"Authorization": f"Bearer {self._token}"})
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            raise SourceError(f"GET {req.full_url}: HTTP {e.code}: {e.read()[:300].decode(errors='replace')}") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise SourceError(f"GET {req.full_url}: {e}") from e

    def rows(self, path: str, **query) -> list[dict]:
        """Every row of the v2 list at PATH, filtered by QUERY (`read_pages`)."""
        return [row for row, _ in read_pages(self._page, path, query)]

    def _page(self, path: str, query: dict) -> dict:
        return self.get(f"{path}?{urllib.parse.urlencode(query)}")

    def projects(self) -> list[dict]:
        return self.rows(f"{V2}/projects")

    def issue(self, key: str, include: tuple[str, ...] = ()) -> dict:
        """The issue item; INCLUDE names the members the default answer leaves out (`reach`)."""
        path = f"{V2}/issues/{urllib.parse.quote(key)}"
        return self._page(path, {"include": ",".join(include)}) if include else self.get(path)

    def stream_issues(self) -> list[dict]:
        """Every open issue labelled `stream`, in any project."""
        return self.rows(f"{V2}/issues", label="stream", open="true")

    def versions(self, artifact_id: str) -> list[dict]:
        """The artifact's versions, oldest first ({number, created_at, size, sha256})."""
        return self.rows(f"{V2}/artifacts/{urllib.parse.quote(artifact_id)}/versions")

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
        return self.rows(f"{V2}/asks", state="open", project=project)

    def agents(self) -> list[dict]:
        return self.rows(f"{V2}/agents")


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
