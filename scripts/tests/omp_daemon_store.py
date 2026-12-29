"""The store in which omp 19's service process keeps its services, for tests: <omp run>/daemon/daemon.db.

The tables are those of omp 19.4.8 (packages/coding-agent/src/daemon/store.ts, migrate). As a command:
omp_daemon_store.py FOLDER NAME OWNER PID HOLD adds the running process PID.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS envs (hash TEXT PRIMARY KEY, env TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS units (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, scope TEXT NOT NULL, scope_key TEXT NOT NULL, key TEXT NOT NULL,
    label TEXT NOT NULL, policy TEXT NOT NULL, proc TEXT, env_hash TEXT REFERENCES envs(hash), snapshot TEXT NOT NULL,
    pid INTEGER, pid_started_at INTEGER, child_fds TEXT, module_state TEXT, output_offset INTEGER NOT NULL DEFAULT 0,
    owner TEXT, completion TEXT NOT NULL DEFAULT '{"capable":false}', pending_completions TEXT NOT NULL DEFAULT '[]',
    updated_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def add(folder: Path, name: str, owner: str, *, state: str = "running", project: str = "/work", pid: int = 0,
        hold: str = "leases", kind: str = "proc") -> str:
    """A row for the service NAME, with the id <name>-id. HOLD is `leases` for one that ends with its session."""
    folder.mkdir(parents=True, exist_ok=True)
    started = ""
    if pid:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        started = f"{boot}:{Path(f'/proc/{pid}/stat').read_text(encoding='utf-8').rsplit(')', 1)[1].split()[19]}"
    ref, scope, policy = f"{name}-id", {"kind": "project", "dir": project}, {"hold": hold}
    snapshot = {"id": ref, "kind": kind, "scope": scope, "key": name, "label": name, "state": state, "policy": policy,
                "pids": [pid] if pid else [], "owner": owner} | ({"processStart": started} if started else {})
    with closing(sqlite3.connect(folder / "daemon.db", timeout=10)) as db, db:
        _ = db.executescript(SCHEMA)
        _ = db.execute(
            "INSERT INTO units (id, kind, scope, scope_key, key, label, policy, snapshot, pid, owner, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
            (ref, kind, json.dumps(scope), project, name, name, json.dumps(policy), json.dumps(snapshot), pid or None, owner))
    return ref


if __name__ == "__main__":
    where, called, session, process, held = sys.argv[1:]
    _ = add(Path(where), called, session, pid=int(process), hold=held)
