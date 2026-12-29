#!/usr/bin/env python3
"""The background services omp runs for its sessions on this machine, read from the stores of both generations of omp.

Up to omp 18, one process per project (`omp __omp_worker_daemon_broker`) runs them, with a record per service in
<run>/daemons/<project>/daemons/<name>/meta.json and the project's directory in <run>/daemons/<project>/scope.json.
From omp 19 on, one process for all sessions of the user (`omp __omp_worker_daemon`) runs them, with a row per service in
<run>/daemon/daemon.db. <run> is ~/.omp/run. A machine has both while sessions of both versions run there, and the
`omp ps` of one version does not know the other's services, so a service is stopped with the program that runs it.

omp_services.py RUN SID: a line for each live service of session SID, with these fields and 0x1f between them: the
project's directory, the name, the name or id that `omp ps` takes, and the program that runs it. A store that cannot be
read is an error, not an empty list.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import cast

# Each process that runs services, by its argument, and the variable in its environment that names its folder.
RUNNERS = {b"__omp_worker_daemon_broker": "OMP_DAEMON_RUNTIME_DIR", b"__omp_worker_daemon": "OMP_DAEMON_DIR"}
ENDED = ("", "exited", "stopped", "failed")


@dataclass(frozen=True)
class Service:
    name: str
    ref: str  # what `omp ps stop` takes for it: its name in its project, or its id
    owner: str  # the session that started it; empty for a process omp runs for itself
    state: str
    project: str
    pid: int
    started: str  # `<boot id>:<start time>` of PID; empty when omp could not read it
    outlives: str  # "detached" or "persist" where it goes on when its session ends, else empty

    @property
    def live(self) -> bool:
        return self.state not in ENDED


def table(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def text(value: object) -> str:
    return value if isinstance(value, str) else ""


def number(value: object) -> int:
    return value if isinstance(value, int) else 0


def from_records(folder: Path, since: float) -> Iterator[Service]:
    scope = folder / "scope.json"
    project = text(table(json.loads(scope.read_bytes())).get("projectDir")) if scope.exists() else ""
    for meta in folder.glob("daemons/*/meta.json"):
        try:
            if meta.stat().st_mtime < since:
                continue
            record = table(table(json.loads(meta.read_bytes())).get("daemon"))
        except (FileNotFoundError, ValueError):
            continue  # it was removed while being read, or is no record
        outlives = next((mode for mode in ("detached", "persist") if record.get(mode)), "")
        yield Service(text(record.get("name")), text(record.get("name")), text(record.get("owner")), text(record.get("state")),
                      project, number(record.get("pid")), text(record.get("processStart")), outlives)


def from_rows(store: Path) -> Iterator[Service]:
    try:
        with closing(sqlite3.connect(f"{store.absolute().as_uri()}?mode=ro", uri=True, timeout=10)) as db:
            rows = cast(list[tuple[str, str]], db.execute("SELECT kind, snapshot FROM units").fetchall())
    except sqlite3.Error as error:
        raise OSError(f"{store}: {error}") from error
    for kind, snapshot in rows:
        unit = table(json.loads(snapshot))
        hold = text(table(unit.get("policy")).get("hold"))
        pids = unit.get("pids")
        pid = number(cast(list[object], pids)[0]) if isinstance(pids, list) and pids else 0
        # Every other kind is a server omp runs for itself, whichever session was the first to need it.
        owner = text(unit.get("owner")) if kind == "proc" else ""
        yield Service(text(unit.get("key")), text(unit.get("id")), owner, text(unit.get("state")),
                      text(table(unit.get("scope")).get("dir")), pid, text(unit.get("processStart")),
                      hold if hold in ("detached", "persist") else "")


def services(folder: Path, since: float = 0) -> Iterator[Service]:
    """The services in the folder of one runner. SINCE skips older records of omp 18, which keeps every ended one."""
    store = folder / "daemon.db"
    return from_rows(store) if store.exists() else from_records(folder, since)


def folders(run: Path) -> list[Path]:
    return [*sorted(run.glob("daemons/*")), *run.glob("daemon")]


def program(folder: Path) -> str:
    """The program of the process that runs FOLDER's services; empty when none does."""
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0")
            named = next((RUNNERS[arg] for arg in argv if arg in RUNNERS), None)
            if named is None:
                continue
            environ = (entry / "environ").read_bytes().split(b"\0")
            where = next((os.fsdecode(item.partition(b"=")[2]) for item in environ if item.startswith(f"{named}=".encode())), "")
            if where and os.path.realpath(where) == os.path.realpath(folder):
                exe = os.readlink(entry / "exe")
                return exe if os.path.exists(exe) else str(entry / "exe")
        except OSError:
            continue  # it ended, or it is another user's
    return ""


def main() -> int:
    if len(sys.argv) != 3:
        print("usage: omp_services.py RUN SID", file=sys.stderr)
        return 2
    for folder in folders(Path(sys.argv[1])):
        own = [service for service in services(folder) if service.live and service.owner == sys.argv[2]]
        runs = program(folder) if own else ""
        for service in own:
            print(service.project, service.name, service.ref, runs, sep="\x1f")
    return 0


if __name__ == "__main__":
    sys.exit(main())
