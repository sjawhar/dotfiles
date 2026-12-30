#!/usr/bin/env python3
"""The live background services that one omp session owns on this machine, from the stores of omp 18 and omp 19.

omp 18 runs services under one broker per project, with a record per service in
<run>/daemons/<project>/daemons/<name>/meta.json. omp 19 runs the services of every session of the user under one daemon,
with its store in <run>/daemon/daemon.db, read here through `omp ps --all --json`. <run> is ~/.omp/run. A machine has
both stores while sessions of both versions run there, and the `omp ps` of one version does not know the other's
services, so each service is stopped with the program that runs it. An omp 18 service is stopped only through its
live broker's program: with the broker gone, the `omp` on PATH may be an omp 19, whose `omp ps stop NAME` takes the one
unit of that name among every session's, so the record of a process that has ended is passed over and one whose
process runs is UNKNOWN. An omp 18 service is stopped in the project its broker folder records (scope.json), since
omp 18's `omp ps stop NAME` with no --dir stops NAME in the project of the directory it runs in, where another
session may own a service of that name: a folder that records no absolute project directory leaves it UNKNOWN. When no
omp 19 program can read the store (the `omp` on PATH is omp 18 and no omp 19 daemon runs), daemon.db is read itself,
read-only: that answers only "SID has no live service there", because nothing on the machine could stop one. omp 19
reads its store with no daemon running by skipping what it cannot decode, so such a read is checked against the store
itself.

omp_services.py RUN SID: one line per live service of SID, with 0x1f between the fields: its project directory (empty
for an omp 19 unit of no project), its name, what `omp ps stop` takes for it, the program to stop it with (empty: the
omp on PATH), and the OMP_DAEMON_DIR to stop it with (empty for omp 18).
/proc is $AGENTBOX_PROC when that is set (a test's fixture /proc, as in scripts/agentbox).
A store that exists but cannot be read, and a directory of one that cannot be listed, are UNKNOWN, not empty: the
script prints the services it could read, then "UNKNOWN: <reason>" on stderr, and exits 3.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import cast

ENDED = frozenset(("", "exited", "stopped", "failed"))
BROKER_ARG = b"__omp_worker_daemon_broker"
DAEMON_ARG = b"__omp_worker_daemon"
UNKNOWN = 3
PS_TIMEOUT = 60
PROC = Path(os.environ.get("AGENTBOX_PROC") or "/proc")


class Unreadable(Exception):
    """A store exists, and nothing could read it."""


@dataclass(frozen=True)
class Service:
    project: str
    name: str
    ref: str
    program: str
    daemon_dir: str = ""


def table(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def text(value: object) -> str:
    return value if isinstance(value, str) else ""


def argv(pid: str) -> list[bytes]:
    try:
        return (PROC / pid / "cmdline").read_bytes().split(b"\0")
    except OSError:
        return []


def exe_path(proc: Path) -> str:
    """The program of the process whose /proc directory is PROC, as a path that runs it. Raises OSError when PROC/exe
    cannot be read."""
    target = os.readlink(proc / "exe")
    return target if os.path.isfile(target) else str(proc / "exe")


def exe(pid: str) -> str:
    try:
        return exe_path(PROC / pid)
    except OSError:
        return ""


def present(path: Path) -> bool:
    """Whether PATH exists. An error other than its absence counts as present: Path.exists() reads such an error as
    absence (ELOOP on every version, an access error too from Python 3.14 on), and a store whose unit may name a live
    process is not empty."""
    try:
        _ = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    return True


def running(pid: object, start: object = None) -> bool:
    """Whether PID names a process that has not ended, and (when START, omp 18's "<boot id>:<start ticks>", is given
    and can be checked) the same process that START names. omp 18's broker.ts pinDaemon reads a record the same way."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        fields = (PROC / str(pid) / "stat").read_text(errors="surrogateescape").rsplit(") ", 1)[1].split()
    except (OSError, IndexError):
        return False
    if fields[0] in ("Z", "X", "x"):
        return False
    if not isinstance(start, str) or len(fields) < 20:
        return True
    try:
        boot = (PROC / "sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return True
    return start == f"{boot}:{fields[19]}"


def broker(folder: Path) -> str:
    """The program of the live omp 18 broker of FOLDER; empty when none runs: no broker.pid, or a torn one, as omp 18's
    broker.ts readLeasePid reads it, or a process that has ended or is no broker. A broker.pid, or the /proc entry of the
    process it names, that exists and cannot be read raises Unreadable: a broker may run."""
    lease = folder / "broker.pid"
    try:
        raw = cast(object, json.loads(lease.read_bytes()))
    except (FileNotFoundError, ValueError):
        return ""
    except OSError as error:
        raise Unreadable(f"{lease}: could not be read, so whether an omp 18 broker runs there is unknown ({error})") from error
    pid = table(raw).get("pid", raw)
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return ""
    proc = PROC / str(pid)
    try:
        if BROKER_ARG not in (proc / "cmdline").read_bytes().split(b"\0"):
            return ""
        return exe_path(proc)
    except (FileNotFoundError, ProcessLookupError):
        return ""
    except OSError as error:
        raise Unreadable(f"{proc}: whether it is the omp 18 broker that {lease} names could not be read ({error})") from error


def listing(directory: Path) -> list[Path]:
    """DIRECTORY's entries, sorted; none when it does not exist or is not a directory (a file holds no record). One that
    exists and cannot be read raises OSError, as omp 18's own reader does (cli/ps-data.ts readdirQuiet): glob() passes
    over it, and a record under it would read as no service."""
    try:
        with os.scandir(directory) as entries:
            return sorted(Path(entry.path) for entry in entries)
    except (FileNotFoundError, NotADirectoryError):
        return []


def omp18(run: Path, sid: str, unknown: list[str]) -> Iterator[Service]:
    """SID's live omp 18 services, each with its live broker's program. What cannot be read or stopped goes in UNKNOWN."""
    try:
        folders = listing(run / "daemons")
    except OSError as error:
        unknown.append(f"{run / 'daemons'}: omp 18's broker folders could not be listed ({error})")
        return
    for folder in folders:
        program: str | None = None
        project: str | None = None
        try:
            records = listing(folder / "daemons")
        except OSError as error:
            unknown.append(f"{folder / 'daemons'}: omp 18's service records could not be listed ({error})")
            continue
        for meta in (record / "meta.json" for record in records):
            try:
                daemon = table(table(cast(object, json.loads(meta.read_bytes()))).get("daemon"))
            except (FileNotFoundError, NotADirectoryError):
                continue
            except (OSError, ValueError) as error:
                unknown.append(f"{meta}: an omp 18 service record that could not be read ({error})")
                continue
            name = text(daemon.get("name"))
            if text(daemon.get("owner")) != sid or text(daemon.get("state")) in ENDED or not name:
                continue
            if program is None:
                try:
                    program = broker(folder)
                except Unreadable as error:
                    unknown.append(f"omp 18 service {name} of {sid}: {error}")
                    break
            if not program:
                if running(daemon.get("pid"), daemon.get("processStart")):
                    pid = daemon.get("pid")
                    unknown.append(f"omp 18 service {name} of {sid}: its broker is gone and its process {pid} still runs; "
                                   + "no omp 18 broker is left to stop it")
                continue
            if project is None:
                scope = folder / "scope.json"
                try:
                    recorded = table(cast(object, json.loads(scope.read_bytes()))).get("projectDir")
                except (OSError, ValueError) as error:
                    unknown.append(f"{scope}: the project of omp 18 service {name} could not be read ({error})")
                    break
                if not isinstance(recorded, str) or not os.path.isabs(recorded):
                    unknown.append(f"{scope}: no project directory for omp 18 service {name} ({recorded!r}), and omp 18's "
                                   + "`omp ps stop` with none stops the service of that name in the project it runs in")
                    break
                project = recorded
            yield Service(project, name, name, program)


def daemons(folder: Path) -> list[str]:
    """Programs of the live omp 19 daemons that hold FOLDER's store."""
    held = {os.path.realpath(folder / "daemon.lock"), os.path.realpath(folder / "daemon.db")}
    found: list[str] = []
    for entry in PROC.iterdir():
        if not entry.name.isdecimal() or DAEMON_ARG not in argv(entry.name):
            continue
        try:
            fds = [os.readlink(fd) for fd in (entry / "fd").iterdir()]
        except OSError:
            continue
        program = exe(entry.name)
        if program and held.intersection(fds) and program not in found:
            found.append(program)
    return found


def board(program: str, folder: Path) -> dict[str, object] | None:
    """`PROGRAM ps --all --json` of FOLDER's store when PROGRAM is an omp 19, else None."""
    try:
        done = subprocess.run([program or "omp", "ps", "--all", "--json"], capture_output=True, timeout=PS_TIMEOUT,
                              env={**os.environ, "OMP_DAEMON_DIR": str(folder)}, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    try:
        answer = table(cast(object, json.loads(done.stdout)))
    except ValueError:
        return None
    return answer if done.returncode == 0 and isinstance(answer.get("reports"), list) else None


def stored(folder: Path, sid: str, tried: str) -> list[Service]:
    """SID's live services in FOLDER's daemon.db, read with sqlite when no omp 19 program can read the store.

    The rows are omp 19's `units` table (daemon/store.ts), each with its board row as JSON in `snapshot`. No program
    here can stop a service, so a live one is Unreadable, and only an empty answer comes back. A unit whose recorded
    processes have all ended is not live: the store keeps the last state of a daemon that died."""
    db = folder / "daemon.db"
    why = f"{db}: no omp 19 `omp ps --all --json` could read it (tried: {tried})"
    try:
        with closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as connection:
            rows = cast(list[tuple[object, object]], connection.execute("SELECT owner, snapshot FROM units").fetchall())
    except sqlite3.Error as error:
        raise Unreadable(f"{why}, nor sqlite: {error}") from error
    live: list[str] = []
    for owner, snapshot in rows:
        try:
            u = table(cast(object, json.loads(text(snapshot))))
        except ValueError as error:
            raise Unreadable(f"{why}, and a unit's snapshot there is not JSON") from error
        if u.get("kind") != "proc" or sid not in (text(u.get("owner")), text(owner)) or text(u.get("state")) in ENDED:
            continue
        pids = [pid for pid in cast(list[object], u.get("pids") or []) if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0]
        if pids and not any(present(PROC / str(pid)) for pid in pids):
            continue
        live.append(text(u.get("label")) or text(u.get("key")) or text(u.get("id")))
    if live:
        raise Unreadable(f"{why}; its sqlite rows name live services of {sid} ({', '.join(live)}), which nothing here can stop")
    return []


def offline(folder: Path, sid: str, answer: dict[str, object], program: str) -> None:
    """Check a board that `PROGRAM ps --all --json` read from FOLDER's store with no omp 19 daemon running.

    omp 19 reads its store then by skipping what it cannot decode (daemon/store.ts readStoredUnits: one `envs` row that
    is not JSON empties the whole read, and a unit row that is not drops that unit), and still answers 0. So the store
    is read here too, read-only. A unit of SID that omp 19 would show as live there (cli/ps-data.ts readOfflineUnits:
    detached, not stopping or ended, its main process running) and that the board left out is Unreadable, and so is a
    store sqlite cannot read."""
    db = folder / "daemon.db"
    why = f"{db}: `{program or 'omp'} ps --all --json` read it with no omp 19 daemon running"
    try:
        with closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=5)) as connection:
            rows = cast(list[tuple[object, object, object]], connection.execute("SELECT id, owner, snapshot FROM units").fetchall())
    except sqlite3.Error as error:
        raise Unreadable(f"{why}, and sqlite could not: {error}") from error
    seen = {text(table(unit).get("id")) for report in cast(list[object], answer["reports"])
            for unit in cast(list[object], table(report).get("units") or [])}
    left: list[str] = []
    for unit_id, owner, snapshot in rows:
        if text(unit_id) in seen:
            continue
        try:
            u = table(cast(object, json.loads(text(snapshot))))
        except ValueError:
            if text(owner) == sid:
                left.append(f"{text(unit_id)}, whose row is not JSON")
            continue
        if u.get("kind") != "proc" or sid not in (text(u.get("owner")), text(owner)) or text(u.get("state")) in (*ENDED, "stopping"):
            continue
        pids = cast(list[object], u.get("pids") or [])
        if table(u.get("policy")).get("survive") == "detached" and pids and running(pids[0]):
            left.append(text(u.get("label")) or text(u.get("key")) or text(unit_id))
    if left:
        raise Unreadable(f"{why}, and left out live services of {sid} that the store holds ({', '.join(left)})")


def omp19(folder: Path, sid: str, unknown: list[str]) -> list[Service]:
    """SID's live omp 19 services in FOLDER's store. Why some may be missing goes in UNKNOWN."""
    try:
        _ = (folder / "daemon.db").stat()  # not exists(): from Python 3.14 on, it reads an access error as absence
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as error:
        unknown.append(f"{folder}: omp 19's store there could not be read ({error})")
        return []
    programs = [*daemons(folder), *([""] if shutil.which("omp") else [])]
    for program in programs:
        answer = board(program, folder)
        if answer is None:
            continue
        found: list[Service] = []
        for report in cast(list[object], answer["reports"]):
            for unit in cast(list[object], table(report).get("units") or []):
                u = table(unit)
                if u.get("kind") != "proc" or text(u.get("owner")) != sid or text(u.get("state")) in ENDED:
                    continue
                scope = table(u.get("scope"))
                project = text(scope.get("dir")) if scope.get("kind") == "project" else ""
                found.append(Service(project, text(u.get("label")) or text(u.get("key")), text(u.get("id")), program, str(folder)))
        if not isinstance(answer.get("daemon"), dict):
            try:
                offline(folder, sid, answer, program)
            except Unreadable as error:
                unknown.append(str(error))
        return found
    try:
        return stored(folder, sid, ", ".join(program or "omp on PATH" for program in programs) or "no omp 19 program")
    except Unreadable as error:
        unknown.append(str(error))
        return []


def services(run: Path, sid: str, daemon_dir: Path | None = None) -> tuple[list[Service], str]:
    """SID's live services in both stores, and why a store or service could not be read (empty when all were read).
    The services that could be read come back with the reason, so a caller still stops them."""
    unknown: list[str] = []
    found = [*omp18(run, sid, unknown), *omp19(daemon_dir or run / "daemon", sid, unknown)]
    return found, "; ".join(unknown)


def main() -> int:
    if len(sys.argv) != 3:
        print("usage: omp_services.py RUN SID", file=sys.stderr)
        return 2
    found, unknown = services(Path(sys.argv[1]), sys.argv[2], Path(os.environ["OMP_DAEMON_DIR"]) if os.environ.get("OMP_DAEMON_DIR") else None)
    for service in found:
        print(service.project, service.name, service.ref, service.program, service.daemon_dir, sep="\x1f")
    if unknown:
        print(f"UNKNOWN: {unknown}", file=sys.stderr)
        return UNKNOWN
    return 0


if __name__ == "__main__":
    sys.exit(main())
