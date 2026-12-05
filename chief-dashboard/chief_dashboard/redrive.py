"""dispatch-check's re-drive: every row that waits on us gets an executor, one message and a time to answer by.

Why it sends instead of printing. On 2026-10-29 the 13:10Z board check found 15 asks Sami had answered that no
session had executed, the oldest 8 d 17 h. A person cleared them by hand at 13:23Z: every one was acted on or routed
in 13 minutes. The 17:10Z run printed the same 12 INFRA rows. A printed line holds nobody and sets no time, so the
count does not fall. Sami's order for changing agent behaviour is an instruction, then cross-review by another agent,
then a programmatic gate, and the next step only after a measurement shows the one before it failed. The hand clear
was the instruction step, and four hours later it had not held.

What it does with each WAITING-ON-US row:

1. **Names an executor**, in this order, and sends only to agent sessions, never to a person and never to a Legion
   controller: for Sami's reply in a comment thread, the session whose comment he replied to, since that is the
   session he answered and a scoreboard's lead may never have read the thread; else the session that opened the ask;
   else the session that claims the issue; else the Legion architect that owns the issue, or, when the issue has none,
   the one that owns the nearest issue above it. An issue's architect is the session Dispatch records in its
   `architect` role, else the Legion architect that holds its claim. Work that is not Legion work goes on to the
   session the stream issue's scoreboard names, else the one the project's own stream scoreboard names, when it names
   exactly one. A session that is not alive is passed over. The architect is reached by its Envoy role
   (`legion-<deployment>-<issue>-architect`), not by its session, and so is a Legion architect that wrote the comment
   or opened the ask, for the issue its title names: an architect's claim outlives its process, and the hub gives a
   role's message to its live holder, hands it to the Legion daemon of a stopped holder, which wakes it, or keeps it
   for the role's next holder. A child of a Legion tree has an architect of its own and carries no claim, so the
   deployment in its role comes from its tree's claim. A Legion controller takes only daemon wakes,
   a person's requests and escalations, and drops every other agent's message unseen while the hub answers that it
   delivered it (dispatch://INFRA-6331/spec#b-r-controller). So a controller is passed over wherever it appears: the
   comment Sami replied to, the ask, the claim, a stream's scoreboard or the project's. A drive recorded to a
   controller is not waited out: the row is driven again at once. When nothing resolves, the row prints as
   `DISPATCH-NO-EXECUTOR` with what was checked about each candidate it passed over, a controller included. That row
   is for the chief to place by hand; it is never dropped and nothing is invented to send it to. The claim holder is
   read whatever the lead roster says, as long as it acted on the issue after Sami wrote: it has already taken the
   issue, so the roster, which governs who a stream's work may be handed to, does not apply (INFRA-1168, 2026-11-07).
2. **Sets a time to acknowledge by** (`ACK_MINUTES`, default 60) and writes it to the ledger
   (`$DASHBOARD_STATE_DIR/redrive.json`), so the next run can tell an acknowledged row from a silent one.
3. **Sends one message** naming the ask, Sami's answer, how long the row has waited, and what an acknowledgement is:
   a reply in the ask's own thread saying it is received, what is being done, and by when. The drive line says what
   the hub answered: sent, handed to the Legion daemon of the architect's stopped session, kept for the role's next
   holder until a time, or NOT DELIVERED. A later run inside the row's time says only whether that drive was sent,
   kept or NOT DELIVERED.
4. **Reports the number that matters** on the next run: `DISPATCH-PAST-ACK`, one line per row whose time to
   acknowledge has passed with no reply, and its count in the summary. That is the number to drive to zero, not the
   raw waiting count. A row past its time is driven again, to the executor that resolves now.

A row disappears from WAITING-ON-US as soon as a session replies in its thread, cites it, or resolves it (that is
dispatch_check's own rule), so "the row is still here" IS "nobody has acknowledged it". A run that covers a row's
issue and no longer sees the row clears its ledger entry.

Liveness is never the registry alone. On 2026-10-29 a paused lane was restarted because a check could not tell
"paused" from "wedged". A session the Dispatch agent registry does not list is looked up in this box's tmux panes
and its pane is read for the pause screen: a paused session is alive, keeps the row, and is sent its message, which
waits for it. Nothing here calls a session dead and nothing here proposes restarting one.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .sources import envoy_role_publish, envoy_send

ACK_MINUTES = 60
STATE_DIR = Path(os.environ.get("DASHBOARD_STATE_DIR", Path.home() / ".local" / "state" / "chief-dashboard"))
# The pause screen omp draws over a paused session's pane.
PAUSE_SCREEN = re.compile(r"P\s?A\s?U\s?S\s?E\s?D")
# The titles the two Legion sessions carry: "Legion architect · INFRA-156" and "Legion controller · INFRA". An
# architect's claim outlives its process, so an architect Envoy does not list is not running, not gone, and its Envoy
# role still reaches it. A controller drops every message another agent sends it, so no row is ever sent to one.
LEGION_ARCHITECT = "Legion architect"
LEGION_CONTROLLER = "Legion controller"
# The machine a Legion deployment's sessions register from ("legion-infra-daemon"): its middle is the deployment's
# project token, which each role token of that deployment carries (roleToken in @legion/contracts).
LEGION_MACHINE = re.compile(r"legion-([a-z0-9]+)-daemon")
ISSUE_KEY = re.compile(r"[A-Z][A-Z0-9]*-[0-9]+")
SESSION_FILE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl")
# Removed from the lead roster on 2026-10-29 (/mnt/nvme/sami/chief/leads.json). A scoreboard that still names one of
# them names no lead: the check must not hand work to a session Sami has taken off the roster.
NOT_LEADS = frozenset({
    "01a13325-a08c-7572-acb7-c79d1750edd5",
    "01a1708b-35e2-746c-9dda-337c0544ec65",
    "01a15237-75c3-7321-befb-e6e1cc57a948",
    "01a14c3d-9d7f-7079-97aa-f810a884c050",
})
# One JSON object as dispatch-check reads it from Dispatch or the ledger keeps it, read field by field.
Json = dict[str, Any]


@dataclass
class Wait:
    """One row that waits on us: the finding's issue, the Dispatch node it is about, its printed text, how long it
    has waited, the session that opened it when it is an ask, the session whose comment Sami replied to when it is a
    comment in a thread (`replied_to`), and the sessions that acted on its issue after Sami wrote (`acted`), which is
    how a claim holder that is carrying the row out is told from one that is not."""

    key: str
    kind: str  # ask | comment | message
    node: str
    text: str
    waited: str
    author: dict | None = None
    question: str = ""
    answer: str = ""
    acted: frozenset[str] = frozenset()
    replied_to: dict | None = None

    @property
    def rid(self) -> str:
        return f"{self.key}|{self.kind}|{self.node}"

    def ref(self, server: str) -> str:
        """Where the executor replies. A message has no page of its own, so its row points at the issue."""
        if self.kind == "message":
            return f"{server}/issues/{self.key}"
        return f"{server}/issues/{self.key}/{self.kind}s/{self.node}"


def _tmux(*args: str, timeout: float = 10) -> str:
    try:
        return subprocess.run(["tmux", *args], capture_output=True, text=True, errors="replace",
                              timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _children(pid: int) -> list[int]:
    try:
        out = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [int(x) for x in out.split()]


def _omp_pid(root: int) -> int | None:
    """The `omp` process under a pane's process, at most three levels down (list_sessions.py in ~/src/scrum)."""
    frontier = [root]
    for _ in range(3):
        nxt: list[int] = []
        for p in frontier:
            for c in _children(p):
                try:
                    if Path(f"/proc/{c}/comm").read_bytes().decode("utf8", "replace").strip() == "omp":
                        return c
                except OSError:
                    continue
                nxt.append(c)
        frontier = nxt
    return None


def _session_of(pid: int) -> str | None:
    """The session id of an omp process, from the transcript file it holds open."""
    try:
        for fd in os.listdir(f"/proc/{pid}/fd"):
            try:
                m = SESSION_FILE.search(os.readlink(f"/proc/{pid}/fd/{fd}"))
            except OSError:
                continue
            if m:
                return m.group(1)
    except OSError:
        pass
    return None


def panes(wanted: set[str], tmux=_tmux) -> dict[str, str]:
    """{session id: pane} for the sessions of WANTED that run in a tmux pane on this box. The scan stops as soon as
    every wanted session is found, so the usual case costs a few panes, not all of them: reading one pane's session
    id walks its process tree, which is far too slow to do for every pane of the box on every row."""
    found: dict[str, str] = {}
    if not wanted:
        return found
    for line in tmux("list-panes", "-a", "-F", "#{pane_id}\t#{pane_pid}").splitlines():
        pane, _, ppid = line.partition("\t")
        if not ppid.strip().isdigit():
            continue
        omp = _omp_pid(int(ppid))
        sid = _session_of(omp) if omp else None
        if sid in wanted:
            found[sid] = pane
            if len(found) == len(wanted):
                break
    return found


class Liveness:
    """running | paused | elsewhere, for a session id.

    The Dispatch agent registry alone never decides. A session it does not list is looked up in this box's panes and
    its pane is read for the pause screen, so a paused lane is never taken for a gone one. `elsewhere` says only
    "not listening on Envoy and no pane here": it never says the session is dead, and nothing restarts it."""

    def __init__(self, live: dict[str, str], locate=None, tmux=_tmux) -> None:
        self.live = live
        self._tmux = tmux
        self._locate = locate or (lambda sid: panes({sid}, tmux=tmux).get(sid))
        self._state: dict[str, str] = {}

    def state(self, sid: str) -> str:
        if sid in self.live:
            return "running"
        if sid in self._state:
            return self._state[sid]
        pane = self._locate(sid)
        if pane is None:
            self._state[sid] = "elsewhere"
        else:
            screen = self._tmux("capture-pane", "-p", "-t", pane)
            self._state[sid] = "paused" if PAUSE_SCREEN.search(screen) else "running"
        return self._state[sid]


@dataclass
class Ledger:
    """What each row was driven to, and by when it must be acknowledged. One JSON file, read and written whole."""

    path: Path
    rows: dict[str, dict] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> Ledger:
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            data = {}
        rows = data.get("rows") if isinstance(data, dict) else None
        return cls(path, rows if isinstance(rows, dict) else {})

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"rows": self.rows}, indent=1, sort_keys=True))
        tmp.replace(self.path)

    def live_row(self, rid: str) -> dict | None:
        """The row's open record, or None when it has none or its last one was cleared."""
        rec = self.rows.get(rid)
        return None if rec is None or rec.get("cleared_at") else rec

    def clear(self, rid: str, when: str) -> None:
        rec = self.live_row(rid)
        if rec is not None:
            rec["cleared_at"] = when


def iso(t: dt.datetime) -> str:
    return t.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _minutes(delta: dt.timedelta) -> str:
    m = int(delta.total_seconds() // 60)
    return f"{m // 60}h {m % 60}m" if abs(m) >= 60 else f"{m}m"


def message(w: Wait, server: str, due: dt.datetime, now: dt.datetime, attempt: int, why: str) -> str:
    """The one message the executor gets: the ask, Sami's answer, how long the row has waited, and what an
    acknowledgement is. ASD-STE100: short sentences, one instruction in each."""
    head = (f"Sami answered this {w.waited} ago and no session has acted on it:" if w.answer else
            f"This has waited {w.waited} for an agent. No session has acted on it:")
    lines = [
        "From the chief of staff's board check. This is not a status request.",
        "",
        head,
        f"  {w.ref(server)}",
    ]
    if w.answer:
        lines.append(f'  His answer: "{w.answer}"')
    if w.question:
        lines.append(f"  It was asked: {w.question[:400]}")
    lines += [
        "",
        f"You are the executor because {why}.",
        "",
        f"Acknowledge by {iso(due)}, in {_minutes(due - now)}.",
        "To acknowledge, write one reply in that thread with three things:",
        "  1. that you have it,",
        "  2. what you do about it,",
        "  3. when it is done.",
        "",
        "Then do the work. If the work is not yours, name in the same thread the session or the issue that holds it.",
        "The next board check reports each row that has no reply after its time. Silence keeps it on that list.",
    ]
    if attempt > 1:
        lines.append(f"This is drive {attempt} of this row. Drive {attempt - 1} got no reply in its thread.")
    return "\n".join(lines)


# What a send came to: a session, or the Legion daemon of a role's stopped session, has the message now
# (`delivered`); the hub keeps it for the role's next live holder (`kept`); or nothing has it (`refused`).
Outcome = Literal["delivered", "kept", "refused"]


@dataclass(frozen=True)
class Executor:
    """Whom a row is sent to: an agent session by its id, or, with ROLE set, a Legion architect by its Envoy role
    token (`envoy_role_publish` says what the hub does with a role's message)."""

    address: str
    label: str
    why: str
    role: bool = False

    @property
    def shown(self) -> str:
        """The address as a drive line prints it."""
        return f"role {self.address}" if self.role else self.address


def title_of(a: Json, live: dict[str, str]) -> str:
    """A session actor's name: the title it carried, else the title the agent registry lists, else its id. A session
    is named by its whole id: eight hex characters are not unique in this fleet (01a16a9e is both the task-making and
    the Rocq speed lead, 2026-11-05), so a prefix in a drive line can name the wrong executor."""
    return (a.get("origin") or {}).get("session_title") or live.get(a["id"]) or a["id"]


def ancestry(meta: dict[str, Json], key: str) -> list[str]:
    """KEY and each issue above it, nearest first, by the parents META records; a loop of parents ends the list."""
    keys: list[str] = []
    k: str | None = key
    while k and k not in keys:
        keys.append(k)
        k = (meta.get(k) or {}).get("parent")
    return keys


def legion_controllers(waits: list[Wait], data: Json) -> set[str]:
    """Every session this run's data names a Legion controller. Three readings can name one: the title the agent
    registry lists for a live session, a stream scoreboard's lead, and the title an actor carried on Dispatch (a
    claim's holder, an ask's author, the author of the comment Sami replied to). One reading is enough, whatever title
    another reading gives the same session."""
    live: dict[str, str] = data["live"]
    named: list[tuple[str | None, str | None]] = list(live.items())
    for st in data["streams"].values():
        lead: Json = st.get("lead") or {}
        named.append((lead.get("session"), lead.get("title")))
    actors: list[Json | None] = [(m.get("claim") or {}).get("actor") for m in data["meta"].values()]
    actors += [a for w in waits for a in (w.author, w.replied_to)]
    named += [(a.get("id"), (a.get("origin") or {}).get("session_title")) for a in actors if a]
    return {sid for sid, title in named if sid and (title or "").startswith(LEGION_CONTROLLER)}


def is_architect(a: Json, live: dict[str, str], controllers: set[str]) -> bool:
    """Whether actor A is a Legion architect's session: a title it carried, or the title the agent registry lists for
    it, says so, and no reading names it a Legion controller."""
    sid: str = a.get("id") or ""
    titles = ((a.get("origin") or {}).get("session_title") or "", live.get(sid) or "")
    return (a.get("kind") == "session" and sid not in controllers
            and any(t.startswith(LEGION_ARCHITECT) for t in titles))


def architect_role(machine: str | None, key: str) -> str | None:
    """The Envoy role of KEY's Legion architect, `legion-<deployment>-<key>-architect` (roleToken in
    @legion/contracts), with the deployment read from MACHINE, the machine a session registered from
    (`LEGION_MACHINE`). None when MACHINE names no Legion deployment or KEY is no issue key."""
    deployment = LEGION_MACHINE.fullmatch(machine or "")
    return f"legion-{deployment[1]}-{key.lower()}-architect" if deployment and ISSUE_KEY.fullmatch(key) else None


class Driver:
    """Re-drives the rows a run found: names an executor, sends, records the time to acknowledge by, and reports the
    rows whose time has passed."""

    def __init__(self, ledger: Ledger, send=envoy_send, publish=envoy_role_publish, ack_minutes: int = ACK_MINUTES,
                 dry_run: bool = False, tmux=_tmux, locate=None) -> None:
        self.ledger = ledger
        self.send = send
        self.publish = publish
        self.ack = dt.timedelta(minutes=ack_minutes)
        self.dry_run = dry_run
        self.tmux = tmux
        self.locate = locate
        self.sent: list[tuple[str, str, str]] = []  # (row id, session or role, message), for the dry run and tests

    # ------------------------------------------------------------------------------------------ the executor
    def candidates(self, w: Wait, data: Json, project: str,
                   controllers: set[str]) -> tuple[list[Executor], list[str]]:
        """(executors, notes): the executors in the order the rule gives, and why the rule left out each candidate it
        found and did not keep. The order: the session whose comment Sami replied to in its thread (he answered that
        session; a scoreboard's lead may never have read the thread), the session that opened the ask, the issue's
        claim holder, and the Legion architect that owns the issue (`architect`). Work that is not Legion work then
        goes on to the lead of the stream the issue belongs to, and last to the lead of the project's own stream when
        the project has exactly one. A claim a person holds is left out: executors are agent sessions. A Legion
        controller is left out wherever it is found, with a note: it drops every message another agent sends it
        (`legion_controllers`). A Legion architect that wrote the comment or opened the ask is reached by its Envoy
        role, for the issue its title names, when its session's machine names its deployment (`architect_role`).

        A claim holder that acted on the issue after Sami wrote is an executor even when the lead roster no longer
        names it: the roster says who a STREAM's work may be handed to, not who has already taken this issue. On
        2026-11-07 INFRA-1168 printed NO-EXECUTOR at 13:27Z although GATE had accepted the item in a comment at
        2026-11-06T22:07:24Z and claimed the issue at 05:46:29Z; the session that opened the ask was dead and GATE
        is off the roster, so nothing was left. A claim held by a session that did not act after the answer, or by
        one that is off the roster and silent, is passed over as before.

        Legion work (`legion`) never goes to a stream's lead or the project's: a lead does not run somebody's Legion
        tree. Legion work with no architect, and no live session that replied, asked or claims, is NO-EXECUTOR, and a
        note says so."""
        out: list[Executor] = []
        notes: list[str] = []
        live: dict[str, str] = data["live"]
        meta: dict[str, Json] = data["meta"]
        streams: dict[str, Json] = data["streams"]

        def add(sid: str | None, label: str | None, why: str, off_roster: bool = False) -> None:
            if not sid or any(c.address == sid for c in out):
                return
            if sid in controllers:
                note = f"{label or sid} ({sid}) is a Legion controller, which drops a message from another agent"
                if note not in notes:
                    notes.append(note)
            elif off_roster or sid not in NOT_LEADS:
                out.append(Executor(sid, label or sid, why))

        for a, why in ((w.replied_to, "you wrote the comment he replied to in this thread"),
                       (w.author, "you opened this ask")):
            if not a or a.get("kind") != "session":
                continue
            role = None
            if is_architect(a, live, controllers):
                # Its Legion-architect title names the issue it runs: "Legion architect · BET-10".
                title = next(t for t in ((a.get("origin") or {}).get("session_title") or "", live.get(a["id"]) or "")
                             if t.startswith(LEGION_ARCHITECT))
                role = architect_role((a.get("origin") or {}).get("machine"), title.partition("·")[2].strip())
            if role is None:
                add(a["id"], title_of(a, live), why)
            elif all(c.address != role for c in out):
                out.append(Executor(role, title_of(a, live), f"{why} (role {role})", role=True))
        claim: Json = ((meta.get(w.key) or {}).get("claim") or {}).get("actor") or {}
        if claim.get("kind") == "session":
            acted = claim["id"] in w.acted
            why = f"you claim {w.key} and acted on it after he wrote" if acted else f"you claim {w.key}"
            add(claim["id"], title_of(claim, live), why, off_roster=acted)
        architect, note = self.architect(w, data, controllers)
        if note:
            notes.append(note)
        if architect is not None:
            if architect.role:
                if all(c.address != architect.address for c in out):
                    out.append(architect)
            else:
                add(architect.address, architect.label, architect.why)
            return out, notes
        if self.legion(w, data, controllers):
            notes.append(f"{w.key} is Legion work, and no Legion architect owns it or an issue above it")
            return out, notes
        for k in ancestry(meta, w.key):
            if "stream" in (meta.get(k) or {}).get("labels", []) or k in streams:
                lead: Json = (streams.get(k) or {}).get("lead") or {}
                add(lead.get("session"), lead.get("title"), f"you lead stream {k}, which {w.key} belongs to")
                break
        # The project fallback names an executor only when the project has ONE stream lead. With several it would be
        # a guess: sorted by key, every unowned INFRA row went to the Rocq speed lead (INFRA-167) ahead of the INFRA
        # lead (INFRA-203), Sami's "@sre" request on INFRA-759 among them (2026-11-05). Such a row is NO-EXECUTOR and
        # its owner is asked instead (Sami, 18:05Z: "A script is not a substitute for just fucking asking"). A
        # controller still counts as one of the leads, so leaving it out never makes another lead the only one.
        leads = self.project_leads(data, project)
        if len(leads) == 1:
            sid, title, key = leads[0]
            add(sid, title, f"you lead {project}'s stream {key} and nothing nearer the issue can take this")
        return out, notes

    @staticmethod
    def architect(w: Wait, data: Json, controllers: set[str]) -> tuple[Executor | None, str]:
        """(the Legion architect that owns W's issue, a note when its role cannot be named). The walk takes the issue,
        then each issue above it, nearest first, and the first one that has an architect gives the owner: an issue
        above is reached only when the issue has no architect of its own. An issue's architect is the session Dispatch
        records in its `architect` role (`data["role_holders"]`), else the Legion architect's session that holds its
        claim. A Legion child has an architect of its own and carries no claim. The architect is reached by its Envoy
        role (`architect_role`). The deployment comes from the machine of the nearest claim, on that issue or an issue
        above it, that a Legion architect's session holds, never from the issue's project: a tree can run in another
        project's deployment, and a child runs in its tree's. With no such claim, or one whose session names no Legion
        machine, the architect's session itself is given, which takes the row only while it is alive, and a note says
        why no role was used."""
        live: dict[str, str] = data["live"]
        meta: dict[str, Json] = data["meta"]
        keys = ancestry(meta, w.key)
        claims: list[Json] = [((meta.get(k) or {}).get("claim") or {}).get("actor") or {} for k in keys]
        for i, k in enumerate(keys):
            owner = next((h["session"] for h in data["role_holders"][k] if h["role"] == "architect"), None)
            if owner is not None:
                # The nearest Legion architect's claim, on K or above it, gives the deployment: a child carries no
                # claim, and its tree's claim is in the same deployment.
                at, a = next(((j, c) for j, c in zip(keys[i:], claims[i:], strict=True)
                              if is_architect(c, live, controllers)), (None, {}))
                label = live.get(owner) or f"{LEGION_ARCHITECT} · {k}"
                no_role = (f"the claim of {at} names no Legion deployment" if at is not None
                           else f"no Legion architect claims {k} or an issue above it")
            elif is_architect(claims[i], live, controllers):
                a = claims[i]
                owner, label, no_role = a["id"], title_of(a, live), f"the claim of {k} names no Legion deployment"
            else:
                continue
            tree = "" if k == w.key else f", and {w.key} is in its tree"
            role = architect_role((a.get("origin") or {}).get("machine"), k)
            if role:
                return Executor(role, label, f"you are the Legion architect of {k} (role {role}){tree}", role=True), ""
            return (Executor(owner, label, f"you are the Legion architect of {k}{tree}"),
                    f"{no_role}, so no Envoy role reaches the architect of {k}")
        return None, ""

    @staticmethod
    def project_leads(data: dict, project: str) -> list[tuple[str, str, str]]:
        """(session, title, stream key) of each lead the project's own stream issues name, without duplicates."""
        found: dict[str, tuple[str, str, str]] = {}
        for key, st in sorted(data["streams"].items()):
            if (st.get("project") or key.rsplit("-", 1)[0]) != project:
                continue
            lead = st.get("lead") or {}
            if lead.get("session") and lead["session"] not in found:
                found[lead["session"]] = (lead["session"], lead.get("title") or lead["session"], key)
        return list(found.values())

    @staticmethod
    def legion(w: Wait, data: Json, controllers: set[str]) -> bool:
        """Whether the row is Legion work: its issue or an issue above it carries the `legion` label, or a Legion
        architect opened it or wrote the comment Sami replied to. A Legion architect that owns the issue or an issue
        above it makes it Legion work too (`architect`)."""
        live: dict[str, str] = data["live"]
        if any(a is not None and is_architect(a, live, controllers) for a in (w.author, w.replied_to)):
            return True
        meta: dict[str, Json] = data["meta"]
        return any("legion" in ((meta.get(k) or {}).get("labels") or []) for k in ancestry(meta, w.key))

    def executor(self, w: Wait, data: Json, liveness: Liveness, project: str,
                 controllers: set[str]) -> tuple[Executor | None, str]:
        """(the executor to send to, how it is reached), or (None, why nothing can take the row). A Legion architect's
        role is always tried ("role"): the hub answers for a role whether its session runs or not. A session is alive
        when it is running or paused; one that is neither is passed over, and the reason says exactly what was
        checked about it."""
        found, notes = self.candidates(w, data, project, controllers)
        passed: list[str] = []
        for c in found:
            if c.role:
                return c, "role"
            state = liveness.state(c.address)
            if state in ("running", "paused"):
                return c, state
            passed.append(f"{c.label} ({c.address}) is not listening on Envoy and has no pane on this box")
        passed += notes
        if not passed:
            passed.append(f"no session opened it, no session claims the issue, and no stream of {project} names a "
                          "lead")
        return None, "; ".join(passed)

    # ------------------------------------------------------------------------------------------ the run
    def __call__(self, out: dict[str, list], waits: list[Wait], data: dict, now: dt.datetime, project: str = "",
                 owner_of=None, owner: str | None = None) -> None:
        """Drives each row of WAITS, rewrites the WAITING-ON-US findings with what it did, and appends the PAST-ACK
        and NO-EXECUTOR findings. OWNER keeps a lead's run to its own rows."""
        liveness = Liveness(data["live"], locate=self.locate, tmux=self.tmux)
        controllers = legion_controllers(waits, data)
        server, lines = data["server"], []
        for w in waits:
            if owner and owner_of is not None and not (owner_of(w.key, data)[1] or "").startswith(owner):
                lines.append((w.key, w.text))
                continue
            drive = self._drive(w, out, data, liveness, server, now, project, controllers)
            lines.append((w.key, w.text + " | " + drive))
        out["WAITING-ON-US"] = lines
        self._clear_gone(waits, data, now)
        if not self.dry_run:
            self.ledger.save()

    def _drive(self, w: Wait, out: dict[str, list[tuple[str | None, str]]], data: Json, liveness: Liveness,
               server: str, now: dt.datetime, project: str, controllers: set[str]) -> str:
        rec: Json | None = self.ledger.live_row(w.rid)
        due = (dt.datetime.fromisoformat(rec["due"].rstrip("Z")).replace(tzinfo=dt.UTC)
               if rec is not None and rec.get("due") else None)
        # The drive the ledger holds, as this run found it: _record below rewrites the same record.
        executor, name = (rec.get("executor"), rec.get("executor_name")) if rec is not None else (None, None)
        shown = f"role {executor}" if rec is not None and rec.get("role") else executor
        # A Legion controller drops a message from another agent unseen, and the hub still answers that it delivered
        # it. A drive recorded to a controller reached nobody, so its time is not waited out: the row is driven now.
        dropped = (rec is not None and not rec.get("role") and bool(executor)
                   and (executor in controllers or str(name or "").startswith(LEGION_CONTROLLER)))
        if rec is not None and due is not None and now <= due and not dropped:
            # The last drive's own outcome: a kept or refused message stays what it was on every run in its time.
            last: Json = rec["attempts"][-1]
            at = last["at"][11:16]
            if last.get("delivered"):
                what = f"was sent this {at}Z"
            elif last.get("kept"):
                what = f"was kept this {at}Z for the role's next holder"
            else:
                what = f"was NOT DELIVERED this {at}Z"
            return f"drive: {name} ({shown}) {what}, acknowledgement due {due:%H:%M}Z, in {_minutes(due - now)}"
        if rec is not None and due is not None and now > due:
            out["PAST-ACK"].append((w.key, f"{w.key} {w.kind} {w.node[:8]}: no reply in its thread "
                                           f"{_minutes(now - due)} after the time set ({iso(due)}); "
                                           f"{len(rec['attempts'])} drive(s) since {rec['first_seen']}; "
                                           f"{w.text[:90]}"))
        found, detail = self.executor(w, data, liveness, project, controllers)
        if found is None:
            self._record(w, None, None, now, detail)
            out["NO-EXECUTOR"].append((w.key, f"{w.key} {w.kind} {w.node[:8]} has waited {w.waited} and nothing can "
                                              f"take it: {detail}. Place it by hand ({w.ref(server)}); {w.text[:90]}"))
            return f"drive: NO EXECUTOR ({detail})"
        attempt = len(rec["attempts"]) + 1 if rec else 1
        new_due = now + self.ack
        text = message(w, server, new_due, now, attempt, found.why)
        outcome, how = self._send(w, found, text, attempt)
        self._record(w, found, new_due, now, why="", outcome=outcome)
        where = "" if found.role or detail == "running" else f", {detail}: the message waits for it"
        before = (f"; drive {attempt - 1} went to {name} ({shown}), a Legion controller, which drops a message from "
                  "another agent") if dropped else ""
        return f"drive {attempt}: {found.label} ({found.shown}){where}; {how}; acknowledge by {iso(new_due)}{before}"

    def _send(self, w: Wait, to: Executor, text: str, attempt: int) -> tuple[Outcome, str]:
        """(what the send came to, what the drive line says of it). A session send is delivered when the hub names
        its recipient; a role publish is read from the hub's answer as `envoy_role_publish` gives it. A failed send,
        the hub's 404 for a role among them, is a refusal."""
        self.sent.append((w.rid, to.address, text))
        if self.dry_run:
            return "delivered", "would send"
        key = f"redrive:{w.rid}:{attempt}"
        try:
            env = (self.publish(to.address, text, idempotency_key=key) if to.role
                   else self.send(to.address, text, idempotency_key=key, source="agent"))
        except Exception as e:  # noqa: BLE001 - a hub failure is reported on the row, the rest of the run still goes
            return "refused", f"NOT DELIVERED ({' '.join(str(e).split())[:120]})"
        if not to.role:
            if env.get("recipient"):
                return "delivered", "sent"
            return "refused", "NOT DELIVERED (no listener on Envoy now)"
        # A kept answer can also name the role's lapsed holder, so `kept` is read before `holder`.
        if env.get("kept"):
            until = env.get("kept_until")
            when = f" until {dt.datetime.fromtimestamp(until / 1000, dt.UTC):%H:%M}Z" if isinstance(until, int) else ""
            return "kept", f"kept{when} for the role's next holder, since no session holds it live"
        if env.get("holder"):
            return "delivered", f"sent to {env['holder']}"
        if env.get("recipient"):
            return "delivered", f"handed to the Legion daemon of its stopped session {env['recipient']}"
        return "refused", "NOT DELIVERED (the hub named no session for the role)"

    def _record(self, w: Wait, found: Executor | None, due: dt.datetime | None, now: dt.datetime, why: str,
                outcome: Outcome = "refused") -> None:
        rec: Json | None = self.ledger.live_row(w.rid)
        if rec is None:
            rec = {"issue": w.key, "kind": w.kind, "node": w.node, "first_seen": iso(now), "attempts": [],
                   "id": str(uuid.uuid4())}
            self.ledger.rows[w.rid] = rec
        rec["cleared_at"] = None
        rec["waited"] = w.waited
        if found is None:
            rec["due"], rec["executor"], rec["executor_name"], rec["no_executor"] = None, None, None, why
            rec.pop("role", None)
            return
        rec.pop("no_executor", None)
        rec["due"], rec["executor"], rec["executor_name"] = iso(due) if due else None, found.address, found.label
        attempt: Json = {"at": iso(now), "executor": found.address, "name": found.label,
                         "due": iso(due) if due else None, "delivered": outcome == "delivered"}
        if found.role:
            rec["role"] = attempt["role"] = True
        else:
            rec.pop("role", None)
        if outcome == "kept":
            attempt["kept"] = True
        rec["attempts"].append(attempt)

    def _clear_gone(self, waits: list[Wait], data: dict, now: dt.datetime) -> None:
        """A row this run covered and no longer sees was acknowledged (a session replied, cited or resolved it, which
        is what takes it off the list); its record closes so a later recurrence starts a fresh drive."""
        here = {w.rid for w in waits}
        covered = set(data["reads"])
        for rid, rec in self.ledger.rows.items():
            if rid not in here and rec.get("issue") in covered and not rec.get("cleared_at"):
                self.ledger.clear(rid, iso(now))
