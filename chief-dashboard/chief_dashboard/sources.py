"""The page's two outside services, read with the machine's Envoy config (~/.config/legion/envoy.json):
Dispatch's REST API (issues, scoreboard files, open asks, live sessions) and the Envoy hub (a note to a lead)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ENVOY_CONFIG = Path(os.environ.get("ENVOY_CONFIG_FILE", Path.home() / ".config" / "legion" / "envoy.json"))


class SourceError(RuntimeError):
    pass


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

    def projects(self) -> list[dict]:
        return self.get("/api/v1/projects")

    def issue(self, key: str) -> dict:
        return self.get(f"/api/v1/issues/{urllib.parse.quote(key)}")

    def stream_issues(self) -> list[dict]:
        """Every open issue labelled `stream`, in any project."""
        return self.get("/api/v1/issues?label=stream&open=true")

    def file_version(self, key: str, slug: str, number: int):
        """One version of an uploaded file, parsed as JSON."""
        return self.get(f"/api/v1/issues/{urllib.parse.quote(key)}/artifacts/{slug}/versions/{number}")

    def open_asks(self, project: str) -> list[dict]:
        return self.get(f"/api/v1/asks/open?project={urllib.parse.quote(project)}")["asks"]

    def agents(self) -> list[dict]:
        return self.get("/api/v1/agents")


def _envoy_post(path: str, fields: dict[str, object], message: str, idempotency_key: str,
                timeout: float) -> dict[str, Any]:
    """POST one message to the Envoy hub's PATH: FIELDS, then the message, its idempotency key, and the urgency and
    reply flag every message from this program carries; the hub's answer, parsed."""
    hub = _config()["envoy"]["url"].rstrip("/")
    body = {**fields, "message": message, "idempotency_key": idempotency_key, "urgency": "med",
            "expects_reply": "optional"}
    req = urllib.request.Request(
        f"{hub}{path}",
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    return json.loads(_open(req, timeout))


def envoy_send(session_id: str, message: str, idempotency_key: str, timeout: float = 20,
               source: str = "human") -> dict:
    """Send `message` to `session_id`; the hub's envelope. Its `recipient` is set when the hub routed it to a live
    subscriber of that session. A retry with the same key is one message. `source` is who the message is from:
    `human` is Sami himself, which agents act on as his own words, and `agent` is this program (the dispatch-check
    re-drive, which carries his answer but is not him)."""
    return _envoy_post("/v1/messages/send", {"source": source, "target_session": session_id}, message,
                       idempotency_key, timeout)


def envoy_sessions(timeout: float = 20) -> list[dict]:
    """Every session the hub knows, with its `topics`. Used to tell who already receives a Dispatch issue's
    messages by subscription, so the standup room does not hand the same line to a lead twice."""
    hub = _config()["envoy"]["url"].rstrip("/")
    req = urllib.request.Request(f"{hub}/v1/sessions", method="GET")
    got = json.loads(_open(req, timeout))
    return got if isinstance(got, list) else got.get("sessions") or []


# The variables that name the agent session a program runs inside, in the order `caller_session` reads them.
SESSION_MARKERS = ("OMP_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "DISPATCH_SESSION_ID")


def caller_session() -> str | None:
    """The agent session this program runs inside, from the first of these that is set and not empty:
    `OMP_SESSION_ID` and `CLAUDE_CODE_SESSION_ID`, which scripts/envoy reads, then `DISPATCH_SESSION_ID`, the id the
    Dispatch plugin exports into an agent's shell (an OMP session in a Legion pod has only this one). None when none
    is set, as from a timer: the program then names no session."""
    for name in SESSION_MARKERS:
        if session := os.environ.get(name):
            return session
    return None


def envoy_role_publish(role: str, message: str, idempotency_key: str, timeout: float = 20) -> dict[str, Any]:
    """Publish `message` to the session that holds the Envoy role ROLE; the hub's answer. The message is always from
    an agent (`source` agent), never from a person or a daemon, and names the agent session that runs this program as
    `source_session` when there is one (`caller_session`). The hub answers:

    - 200 with `holder` when the role's live holder took the message, or with `recipient` when no session holds it
      live and the hub handed the message to the Legion daemon of the role's stopped session, which wakes it;
    - 202 with `kept` true when it keeps the message for the role's next live holder until `kept_until` (ms), and
      raises a wake for the role. When the publish names a sender session, the hub tells that session if the kept
      copy expires unread;
    - 404, which raises SourceError here, when it kept nothing; its answer says why.

    The topic names the role alone (`notifications.role.<role>`), as Legion's own messages to an architect do.
    `handoff` asks for the hand-off from a hub that would not try it for this sender by default. A retry with the
    same key is one message."""
    fields: dict[str, object] = {"source": "agent", "topic": f"notifications.role.{role}", "handoff": True}
    if session := caller_session():
        fields["source_session"] = session
    return _envoy_post("/v1/messages/publish", fields, message, idempotency_key, timeout)
