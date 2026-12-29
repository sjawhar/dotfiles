"""scripts/omp_services.py finds a session's services in the stores of both generations of omp, and the program that
runs each: the `omp` on PATH does not know the services of an omp of the other generation."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
from omp_daemon_store import add

SCRIPT = Path(__file__).resolve().parents[1] / "omp_services.py"
SID = "01daaaaa-0000-7000-8000-000000000001"
OTHER = "01daaaaa-0000-7000-8000-000000000002"


def listed(run: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, SCRIPT, run, SID], capture_output=True, text=True, check=False)


def old_service(folder: Path, name: str, owner: str, state: str = "running") -> None:
    record = folder / "daemons" / name / "meta.json"
    record.parent.mkdir(parents=True)
    _ = (folder / "scope.json").write_text(json.dumps({"projectDir": "/work/project"}), encoding="utf-8")
    _ = record.write_text(json.dumps({"daemon": {"name": name, "owner": owner, "state": state}}), encoding="utf-8")


def test_each_live_service_of_the_session_comes_with_the_program_that_runs_it(tmp_path: Path) -> None:
    run = tmp_path / "run"
    old, new = run / "daemons/c0de", run / "daemon"
    for name, owner, state in (("ticks", SID, "ready"), ("over", SID, "exited"), ("theirs", OTHER, "running")):
        old_service(old, name, owner, state)
        _ = add(new, name, owner, state=state, project="/work/other project")
    _ = add(new, "language server", SID, kind="lsp")
    runners: list[subprocess.Popen[bytes]] = []
    try:
        for folder, argument, variable in ((old, "__omp_worker_daemon_broker", "OMP_DAEMON_RUNTIME_DIR"),
                                           (new, "__omp_worker_daemon", "OMP_DAEMON_DIR")):
            program = tmp_path / argument / "omp"
            program.parent.mkdir()
            _ = shutil.copy(os.path.realpath("/bin/bash"), program)
            runners.append(subprocess.Popen([program, "-c", "read -r _", argument], stdin=subprocess.PIPE,
                                            env={variable: str(folder)}))
        time.sleep(0.2)
        got = listed(run)
    finally:
        for runner in runners:
            _ = runner.communicate()
    assert (got.returncode, got.stderr) == (0, "")
    assert [line.split("\x1f") for line in got.stdout.splitlines()] == [
        ["/work/project", "ticks", "ticks", str(tmp_path / "__omp_worker_daemon_broker/omp")],
        ["/work/other project", "ticks", "ticks-id", str(tmp_path / "__omp_worker_daemon/omp")],
    ]


@pytest.mark.parametrize("content", [b"no database at all, only text that is long enough for a header", b""])
def test_a_store_that_cannot_be_read_is_an_error(tmp_path: Path, content: bytes) -> None:
    store = tmp_path / "run/daemon/daemon.db"
    store.parent.mkdir(parents=True)
    _ = store.write_bytes(content)
    got = listed(tmp_path / "run")
    assert got.returncode != 0
    assert str(store) in got.stderr.splitlines()[-1]
