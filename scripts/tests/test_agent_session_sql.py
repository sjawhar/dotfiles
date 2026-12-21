"""Exercise launcher configuration and adoption, with Postgres at the psql boundary."""

import json
import os
import subprocess
from pathlib import Path
from typing import Protocol, cast

import pytest

DOTFILES = Path(__file__).resolve().parents[2]
SID = "01a1f00d-0000-7000-8000-00000000a001"

class Run(Protocol):
    def __call__(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]: ...


Fixture = tuple[Run, Path, Path, Path, Path, Path]



def executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(body)
    path.chmod(0o755)


@pytest.fixture
def launch(tmp_path: Path) -> Fixture:
    home = tmp_path / "home"
    runtime = tmp_path / "runtime"
    scripts = tmp_path / "dotfiles/scripts"
    scripts.mkdir(parents=True)
    for name in ("agent-spend-env.sh", "omp-session-adopt.py"):
        (scripts / name).symlink_to(DOTFILES / "scripts" / name)
    executable(scripts / "agent-secrets-session", '#!/bin/bash\nexec "$@"\n')
    executable(scripts / "omp-session-live", '#!/bin/bash\n[[ -n ${HELD:-} ]] && printf "42\\tomp\\n"\n')
    executable(tmp_path / "bin/omp", '''#!/bin/bash
printf '%s\\n' "${OMP_SESSION_STORAGE:-files}" "${OMP_SESSION_SQL_DSN_FILE:-none}" "${OMP_SESSION_SQL_CREATE_TABLE:-unset}" "${OMP_SESSION_EXCLUSIVE:-unset}"
''')
    executable(tmp_path / "bin/psql", '''#!/usr/bin/python3
import json, os, sys
from pathlib import Path
query = sys.stdin.read()
for path, mtime in json.loads(Path(os.environ['ROWS']).read_text()).items():
    if "'" + path + "'" in query:
        print(json.dumps([path, mtime]))
''')
    rows = tmp_path / "rows.json"
    _ = rows.write_text("{}")
    dsn = runtime / "omp-session-sql/dsn"
    dsn.parent.mkdir(parents=True)
    _ = dsn.write_text("postgres://test@127.0.0.1:5432/omp_sessions?sslmode=disable\n")
    transcript = home / ".omp/agent/sessions/--another-workspace--" / f"2026-12-21T00-00-00-000Z_{SID}.jsonl"
    transcript.parent.mkdir(parents=True)
    _ = transcript.write_text('{"type":"session","id":"' + SID + '"}\n')
    child = transcript.with_suffix("") / "child.jsonl"
    child.parent.mkdir()
    _ = child.write_text('{"type":"session","id":"child"}\n')
    importer = home / ".local/libexec/omp-session-sql/sweep"
    importer.parent.mkdir(parents=True)
    _ = importer.write_text('''import json, os
from pathlib import Path
PINNED_BEGIN = "BEGIN;\\n"
def import_one(dsn, path, size, mtime_ms):
    assert dsn.startswith("postgres://test@") and size == Path(path).stat().st_size
    assert "INSERT INTO public.omp_session_files" in PINNED_BEGIN
    table = Path(os.environ["ROWS"])
    rows = json.loads(table.read_text())
    assert path not in rows, "would overwrite a row"
    rows[path] = mtime_ms
    table.write_text(json.dumps(rows))
    return True, "verified-digest", "", 0
''')
    env = {
        "PATH": f"{tmp_path}/bin:/usr/bin:/bin", "HOME": str(home),
        "XDG_RUNTIME_DIR": str(runtime), "AGENT_SESSION_NVME_HOME": str(tmp_path / "nvme"),
        "DOTFILES_DIR": str(scripts.parent), "ROWS": str(rows),
    }

    def run(*args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(DOTFILES / "scripts/agent-session"), "omp", *args],
                              cwd=tmp_path, env=env | extra, capture_output=True, text=True, timeout=10)

    return run, dsn, transcript, child, rows, importer


def test_fresh_launch_uses_box_account_route(launch: Fixture) -> None:
    run, dsn, *_ = launch
    got = run("-p", "hello")
    assert got.returncode == 0, got.stderr
    assert got.stdout.splitlines() == ["sql", str(dsn), "0", "unset"]


def test_machine_without_dsn_keeps_file_storage(launch: Fixture) -> None:
    run, dsn, *_ = launch
    _ = dsn.write_text("")
    got = run("-p", "hello")
    assert got.returncode == 0, got.stderr
    assert got.stdout.splitlines() == ["files", "none", "unset", "unset"]


@pytest.mark.parametrize("selector", ["id", "prefix", "path"])
def test_missing_row_imports_tree_before_resume(launch: Fixture, selector: str) -> None:
    run, dsn, transcript, child, rows, _ = launch
    target = {"id": SID, "prefix": SID[:8], "path": str(transcript)}[selector]
    got = run("--resume", target)
    assert got.returncode == 0, got.stderr
    assert list(cast(dict[str, int], json.loads(rows.read_text()))) == [str(child), str(transcript)]
    assert got.stdout.splitlines() == ["sql", str(dsn), "0", "1"]


def test_existing_newer_row_is_not_replaced_on_second_resume(launch: Fixture) -> None:
    run, dsn, transcript, _, rows, importer = launch
    stored_ms = transcript.stat().st_mtime_ns // 1_000_000 + 30_000
    original = json.dumps({str(transcript): stored_ms})
    _ = rows.write_text(original)
    importer.unlink()
    for _ in range(2):
        got = run("--resume", SID)
        assert got.returncode == 0, got.stderr
        assert got.stdout.splitlines() == ["sql", str(dsn), "0", "1"]
        assert rows.read_text() == original


def test_local_file_changed_after_row_blocks_resume(launch: Fixture) -> None:
    run, _, transcript, _, rows, _ = launch
    stored_ms = transcript.stat().st_mtime_ns // 1_000_000
    _ = rows.write_text(json.dumps({str(transcript): stored_ms}))
    os.utime(transcript, ns=(transcript.stat().st_atime_ns, (stored_ms + 30_000) * 1_000_000))
    got = run("--resume", SID)
    assert got.returncode != 0
    assert "newer than" in got.stderr
    assert got.stdout == ""


def test_missing_importer_blocks_resume(launch: Fixture) -> None:
    run, _, _, _, rows, importer = launch
    importer.unlink()
    got = run("--resume", SID)
    assert got.returncode != 0
    assert "omp-session-sql/install.sh" in got.stderr
    assert rows.read_text() == "{}"
    assert got.stdout == ""


def test_sql_only_resume_sets_exclusive(launch: Fixture) -> None:
    run, dsn, transcript, *_ = launch
    transcript.unlink()
    got = run("--resume", SID)
    assert got.returncode == 0, got.stderr
    assert got.stdout.splitlines() == ["sql", str(dsn), "0", "1"]


def test_live_guard_refuses_before_adoption(launch: Fixture) -> None:
    run, _, _, _, rows, _ = launch
    got = run("--resume", SID, HELD="1")
    assert got.returncode == 3
    assert "running already" in got.stderr
    assert rows.read_text() == "{}"
    assert got.stdout == ""
