"""scripts/agent-session leaves omp on file storage, as on the laptop, and passes a caller's own SQL
store through unchanged. sami-devbox's route to the session database (scripts/omp-session-dsn, its
DSN file in $XDG_RUNTIME_DIR and the ~/.omp/session-sql-enabled marker) is gone: a leftover DSN file
or marker selects nothing. omp, the secrets wrapper and omp-session-live are stubs; the stub omp
prints the storage settings it got, one per line."""

import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

DOTFILES = Path(__file__).resolve().parents[2]
SID = "01a1f00d-0000-7000-8000-00000000a001"

Run = Callable[..., subprocess.CompletedProcess[str]]


def executable(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(body)
    path.chmod(0o755)


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    scripts = tmp_path / "dotfiles/scripts"
    scripts.mkdir(parents=True)
    (scripts / "agent-spend-env.sh").symlink_to(DOTFILES / "scripts/agent-spend-env.sh")
    executable(scripts / "agent-secrets-session", '#!/bin/bash\nexec "$@"\n')
    # A resume asks whether an omp runs the session: HELD says one does.
    executable(scripts / "omp-session-live", '#!/bin/bash\nprintf "%s\\n" "$*" >>"$CALLS.live"\n'
               '[[ -n ${HELD:-} ]] && printf "42\\tomp\\n"\n')
    executable(tmp_path / "bin/omp", '#!/bin/bash\nprintf "%s\\n" "${OMP_SESSION_STORAGE:-files}" '
               '"${OMP_SESSION_SQL_DSN_FILE:-none}" "${OMP_SESSION_SQL_CREATE_TABLE:-unset}" '
               '"${OMP_SESSION_EXCLUSIVE:-unset}" "${OMP_SESSION_FILE_STORAGE-unset}"\n'
               'printf "%s\\0" "$@" >"$CALLS.argv"\n')
    (tmp_path / "home").mkdir()
    (tmp_path / "runtime").mkdir()
    return tmp_path


@pytest.fixture
def run(tree: Path) -> Run:
    env = {
        "PATH": f"{tree}/bin:/usr/bin:/bin", "HOME": str(tree / "home"),
        "XDG_RUNTIME_DIR": str(tree / "runtime"), "AGENT_SESSION_NVME_HOME": str(tree / "nvme"),
        "DOTFILES_DIR": str(tree / "dotfiles"), "CALLS": str(tree / "calls"),
    }

    def launch(*args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(DOTFILES / "scripts/agent-session"), "omp", *args], cwd=tree,
                              env=env | extra, capture_output=True, text=True, timeout=60, check=False)

    return launch


@pytest.mark.parametrize("leftovers", [False, True])
def test_omp_runs_on_file_storage(tree: Path, run: Run, leftovers: bool) -> None:
    """With nothing of the box's route, as on the laptop, and with what the box's route writer left
    (its DSN file in the runtime directory and its opt-in marker), omp gets no SQL setting, and a
    resume is checked against a live writer as every file-storage resume is."""
    if leftovers:
        dsn = tree / "runtime/omp-session-sql/dsn"
        dsn.parent.mkdir()
        _ = dsn.write_text("postgres://test@127.0.0.1:5432/omp_sessions?sslmode=disable\n")
        (tree / "home/.omp").mkdir()
        (tree / "home/.omp/session-sql-enabled").touch()
    got = run("--resume", SID)
    assert got.returncode == 0, got.stderr
    assert got.stdout.splitlines() == ["files", "none", "unset", "1", "unset"]
    assert (tree / "calls.argv").read_bytes() == f"--resume\0{SID}\0".encode()
    assert (tree / "calls.live").read_text().split() == ["--wait", "60", SID]


def test_a_callers_sql_store_reaches_omp_unchanged(tree: Path, run: Run) -> None:
    """A caller that passes a SQL store of its own keeps it; such a session has no transcript file
    here, so no live-writer check runs."""
    got = run("--resume", SID, OMP_SESSION_STORAGE="sql", OMP_SESSION_SQL_DSN_FILE="/run/caller/dsn")
    assert got.returncode == 0, got.stderr
    assert got.stdout.splitlines() == ["sql", "/run/caller/dsn", "unset", "1", "unset"]
    assert not (tree / "calls.live").exists()


@pytest.mark.parametrize("held", [False, True])
def test_file_storage_knob_drops_a_callers_sql_settings(tree: Path, run: Run, held: bool) -> None:
    """OMP_SESSION_FILE_STORAGE=1 keeps one launch on file storage: omp gets no SQL setting the
    caller passed, the knob itself is unset for omp, and the live-writer check still applies."""
    knob = {"OMP_SESSION_FILE_STORAGE": "1", "OMP_SESSION_STORAGE": "sql",
            "OMP_SESSION_SQL_DSN_FILE": "/run/caller/dsn", "OMP_SESSION_SQL_CREATE_TABLE": "1"}
    got = run("--resume", SID, **knob, **({"HELD": "1"} if held else {}))
    if held:
        assert got.returncode == 3 and "running already" in got.stderr, got.stderr
        assert not (tree / "calls.argv").exists()
    else:
        assert got.returncode == 0, got.stderr
        assert got.stdout.splitlines() == ["file", "none", "unset", "1", "unset"]


@pytest.mark.parametrize("command", ["plugin", "plugins"])
def test_plugin_command_gets_no_session_setting(tree: Path, run: Run, command: str) -> None:
    got = run(command, "marketplace", "list")
    assert got.returncode == 0, got.stderr
    assert got.stdout.splitlines() == ["files", "none", "unset", "unset", "unset"]
    assert (tree / "calls.argv").read_bytes() == command.encode() + b"\0marketplace\0list\0"


def test_box_runner_relaunch_stays_on_file_storage(tree: Path, run: Run) -> None:
    """An agent box's runner (scripts/agentbox-run.ts, here this test process) relaunches its
    session on file storage."""
    got = run("--resume", SID, AGENTBOX_BOX="agentbox-1234", AGENTBOX_RUNNER_PID=str(os.getpid()))
    assert got.returncode == 0, got.stderr
    assert got.stdout.splitlines() == ["file", "none", "unset", "1", "unset"]
