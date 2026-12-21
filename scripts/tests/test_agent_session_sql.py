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
    for name in ("agent-spend-env.sh", "omp-session-adopt.py", "omp-session-dsn"):
        (scripts / name).symlink_to(DOTFILES / "scripts" / name)
    executable(scripts / "agent-secrets-session", '#!/bin/bash\nexec "$@"\n')
    executable(tmp_path / "bin/logger", "#!/bin/sh\nexit 0\n")
    executable(tmp_path / "bin/systemctl", "#!/bin/sh\nexit 1\n")
    executable(tmp_path / "bin/curl", '#!/bin/sh\n[ -n "$DSN_ACCOUNT" ] && printf "%s\\n" "$DSN_ACCOUNT"\n')
    executable(tmp_path / "bin/yq", '#!/bin/sh\ncase "$(cat "$3")" in (*"autoResume: true"*) echo true;; esac\n')
    executable(scripts / "omp-session-live", '''#!/bin/bash
if [[ "${1:-}" == --list ]]; then
    [[ -z ${LIVE_IDS:-} ]] || printf '%s\\n' "$LIVE_IDS"
    exit 0
fi
[[ -n ${HELD:-} ]] && printf "42\\tomp\\n"
''')
    executable(tmp_path / "bin/omp", '''#!/bin/bash
printf '%s\\n' "${OMP_SESSION_STORAGE:-files}" "${OMP_SESSION_SQL_DSN_FILE:-none}" "${OMP_SESSION_SQL_CREATE_TABLE:-unset}" "${OMP_SESSION_EXCLUSIVE:-unset}"
''')
    executable(tmp_path / "bin/psql", '''#!/usr/bin/python3
import hashlib, json, os, re, sys
from pathlib import Path
query = sys.stdin.read()
table = Path(os.environ['ROWS'])
rows = json.loads(table.read_text())
if 'SELECT json_build_array' in query and 'sha256(' not in query:
    with table.with_name('reads.log').open('a') as log:
        log.write('read\\n')
if 'INSERT INTO public.omp_session_files' in query:
    inserts = re.findall(r"VALUES \\('([^']+)', '', (\\d+), 0\\)", query)
    assert query.count('COMMIT;') == 1 and len(inserts) > 0
    if root := os.environ.get('RACE_ROOT'):
        alias, sid = os.environ["RACE_ALIAS"], os.environ["RACE_SID"]
        assert root == inserts[-1][0]
        rows[alias] = int(inserts[-1][1])
        table.write_text(json.dumps(rows))
        lock = query.find("pg_advisory_xact_lock")
        recheck = query.find("IF EXISTS")
        insert = query.find("INSERT INTO public.omp_session_files")
        if 0 <= lock < recheck < insert and sid in query[lock:insert]:
            sys.exit(1)
    for path, mtime in inserts:
        assert path not in rows, 'would overwrite a row'
        rows[path] = int(mtime)
    table.write_text(json.dumps(rows))
elif match := re.search(r"WHERE i.session_id (LIKE|=) '([0-9a-f-]+)%?'", query):
    for path in rows:
        sid = Path(path).stem.rsplit("_", 1)[-1]
        if (sid.startswith(match[2]) if match[1] == 'LIKE' else sid == match[2]):
            print(json.dumps(path))
elif "sha256(" in query:
    contents = json.loads(os.environ.get("ROW_CONTENTS", "{}"))
    for path in rows:
        if "'" + path + "'" in query:
            data = contents[path].encode() if path in contents else Path(path).read_bytes()
            print(json.dumps([path, hashlib.sha256(data).hexdigest()]))
else:
    sizes = json.loads(os.environ.get("ROW_LENGTHS", "{}"))
    dirs = re.findall(r"""path COLLATE "C" >= '([^']+)'""", query)
    for path, mtime in rows.items():
        if "'" + path + "'" in query or any(path.startswith(base) for base in dirs):
            file = Path(path)
            print(json.dumps([path, mtime, sizes.get(path, file.stat().st_size if file.is_file() else 0)]))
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
    _ = importer.write_text('''import json
from pathlib import Path
PINNED_BEGIN = "BEGIN;\\n"
def header_session_id(path):
    return json.loads(Path(path).read_text().splitlines()[0])["id"]
def write_import_script(stream, path, size, mtime_ms):
    assert PINNED_BEGIN == "" and size == Path(path).stat().st_size
    stream.write("DO $$ BEGIN END $$;\\nCOMMIT;\\n")
    return "verified-digest", size, 0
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
    assert got.stdout.splitlines() == ["sql", str(dsn), "0", "1"]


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
    run, dsn, transcript, child, rows, importer = launch
    stored_ms = transcript.stat().st_mtime_ns // 1_000_000 + 30_000
    original = json.dumps({str(transcript): stored_ms, str(child): stored_ms})
    _ = rows.write_text(original)
    importer.unlink()
    for _ in range(2):
        got = run("--resume", SID)
        assert got.returncode == 0, got.stderr
        assert got.stdout.splitlines() == ["sql", str(dsn), "0", "1"]
        assert rows.read_text() == original


def test_local_file_changed_after_row_blocks_resume(launch: Fixture) -> None:
    run, _, transcript, child, rows, _ = launch
    stored_ms = transcript.stat().st_mtime_ns // 1_000_000
    _ = rows.write_text(json.dumps({str(transcript): stored_ms,
                                    str(child): child.stat().st_mtime_ns // 1_000_000}))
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


@pytest.mark.parametrize("args", [
    (), ("--continue",), ("-c",), ("--resume",), ("-r",), ("--resume=",),
    ("--continue", "--model", "openai/gpt-4o"),
])
def test_every_launch_adopts_the_working_directory_before_omp(launch: Fixture, args: tuple[str, ...]) -> None:
    run, _, transcript, child, rows, _ = launch
    other = transcript.with_name(transcript.name.replace(SID, "01a1f00d-0000-7000-8000-00000000a003"))
    _ = other.write_text(transcript.read_text().replace(SID, "01a1f00d-0000-7000-8000-00000000a003"))
    _ = (transcript.parents[2] / "config.yml").write_text("autoResume: true\n")
    got = run(*args, PI_CODING_AGENT_SESSION_DIR=str(transcript.parent))
    assert got.returncode == 0, got.stderr
    assert got.stdout.splitlines()[-1] == "1"
    assert set(cast(dict[str, int], json.loads(rows.read_text()))) == {str(transcript), str(child), str(other)}
    assert rows.with_name("reads.log").read_text().splitlines() == ["read"]


def test_live_file_session_is_not_adopted(launch: Fixture) -> None:
    run, _, transcript, _, rows, _ = launch
    got = run(PI_CODING_AGENT_SESSION_DIR=str(transcript.parent), LIVE_IDS=SID)
    assert got.returncode == 0, got.stderr
    assert got.stdout.splitlines()[-1] == "1"
    assert rows.read_text() == "{}"


def test_continue_with_intervening_options_adopts_an_id_in_another_bucket(launch: Fixture) -> None:
    run, _, transcript, child, rows, _ = launch
    got = run("--continue", "--model", "openai/gpt-4o", SID)
    assert got.returncode == 0, got.stderr
    assert set(cast(dict[str, int], json.loads(rows.read_text()))) == {str(transcript), str(child)}


@pytest.mark.parametrize("args", [("-p", "--", SID), ("--no-session",), ("--fresh",)])
def test_fresh_launch_does_not_adopt_or_block_on_legacy_conflict(launch: Fixture, args: tuple[str, ...]) -> None:
    run, _, transcript, _, rows, _ = launch
    original = json.dumps({str(transcript): 1})
    _ = rows.write_text(original)
    got = run(*args, PI_CODING_AGENT_SESSION_DIR=str(transcript.parent))
    assert got.returncode == 0, got.stderr
    assert rows.read_text() == original


def test_legacy_conflict_blocks_only_unnamed_resume(launch: Fixture) -> None:
    run, _, transcript, _, rows, _ = launch
    sid = "01b1f00d-0000-7000-8000-00000000a003"
    other = transcript.with_name(transcript.name.replace(SID, sid))
    _ = other.write_text(transcript.read_text().replace(SID, sid))
    original = json.dumps({str(transcript): 1, str(other): transcript.stat().st_mtime_ns // 1_000_000 + 60_000})
    _ = rows.write_text(original)
    for args in (("--resume", sid), ("--resume", sid[:8]), ("--resume", str(other)),
                 ("-c", sid[:8]), (f"--continue={sid[:8]}",), ("--continue", str(other)),
                 ("--no-session",)):
        got = run(*args, PI_CODING_AGENT_SESSION_DIR=str(transcript.parent))
        assert got.returncode == 0, got.stderr
    got = run("-c", PI_CODING_AGENT_SESSION_DIR=str(transcript.parent))
    assert got.returncode == 3 and str(transcript) in got.stderr
    assert "omp --resume" in got.stderr and got.stdout == ""
    assert rows.read_text() == original


def test_ambiguous_resume_prefix_names_matches_in_other_buckets(launch: Fixture) -> None:
    run, _, transcript, _, rows, _ = launch
    other = transcript.parent.with_name("-other") / transcript.name.replace(SID, SID[:-1] + "2")
    other.parent.mkdir()
    _ = other.write_text(transcript.read_text().replace(SID, SID[:-1] + "2"))
    got = run("--resume", SID[:8])
    assert got.returncode == 3
    assert "ambiguous" in got.stderr and str(transcript) in got.stderr and str(other) in got.stderr
    assert rows.read_text() == "{}" and got.stdout == ""


@pytest.mark.parametrize("flag", ["--resume=", "--continue", "--resume-prefix", "--resume-path"])
def test_sql_only_named_resume_is_not_blocked_by_an_unrelated_stale_tree(launch: Fixture, flag: str) -> None:
    run, _, transcript, _, rows, _ = launch
    sid = "01b1f00d-0000-7000-8000-00000000a003"
    other = transcript.with_name(transcript.name.replace(SID, sid))
    original = json.dumps({str(transcript): 1, str(other): 2})
    _ = rows.write_text(original)
    args = {"--resume=": (flag + sid,), "--continue": (flag, sid),
            "--resume-prefix": ("--resume", sid[:8]), "--resume-path": ("--resume", str(other))}
    got = run(*args[flag], PI_CODING_AGENT_SESSION_DIR=str(transcript.parent))
    assert got.returncode == 0, got.stderr
    assert rows.read_text() == original


@pytest.mark.parametrize("args", [("--continue",), ("--resume", SID)])
@pytest.mark.parametrize("same_content", [False, True])
def test_equal_size_and_mtime_require_identical_contents(
    launch: Fixture, args: tuple[str, ...], same_content: bool,
) -> None:
    run, _, transcript, child, rows, _ = launch
    contents = transcript.read_text()
    other = contents if same_content else contents.replace('"session"', '"Session"')
    assert len(contents) == len(other)
    original = json.dumps({str(path): path.stat().st_mtime_ns // 1_000_000 for path in (transcript, child)})
    _ = rows.write_text(original)
    got = run(*args, PI_CODING_AGENT_SESSION_DIR=str(transcript.parent),
              ROW_LENGTHS=json.dumps({str(path): path.stat().st_size for path in (transcript, child)}),
              ROW_CONTENTS=json.dumps({str(transcript): other, str(child): child.read_text()}))
    if same_content:
        assert got.returncode == 0, got.stderr
    else:
        assert got.returncode == 3 and str(transcript) in got.stderr and "content differs" in got.stderr
        assert got.stdout == ""
    assert rows.read_text() == original


def test_ambiguous_prefix_reports_a_local_and_sql_only_match(launch: Fixture) -> None:
    run, _, transcript, _, rows, _ = launch
    other = transcript.parent.with_name("-other") / transcript.name.replace(SID, SID[:-1] + "2")
    original = json.dumps({str(other): 1})
    _ = rows.write_text(original)
    got = run("--resume", SID[:8])
    assert got.returncode == 3
    assert "ambiguous" in got.stderr and str(transcript) in got.stderr and str(other) in got.stderr
    assert rows.read_text() == original and got.stdout == ""

def test_in_box_named_resume_requires_adoption_from_the_host(launch: Fixture) -> None:
    run, _, _, _, rows, _ = launch
    got = run("--resume", SID, AGENTBOX_BOX="agentbox-1234")
    assert got.returncode == 3 and "agentbox new" in got.stderr
    assert rows.read_text() == "{}" and got.stdout == ""


@pytest.mark.parametrize("mode", ["continue", "auto", "fresh", "unrelated-option-id", "separated-id"])
def test_live_newer_file_only_session_cannot_be_silently_skipped(launch: Fixture, mode: str) -> None:
    run, _, transcript, _, rows, _ = launch
    work = transcript.parents[4] / "project"
    work.mkdir()
    bucket = transcript.parents[1] / "-project"
    _ = transcript.parent.rename(bucket)
    path = bucket / transcript.name
    older = bucket / path.name.replace(SID, "01a1f00d-0000-7000-8000-00000000a004")
    original = json.dumps({str(older): path.stat().st_mtime_ns // 1_000_000 - 60_000})
    _ = rows.write_text(original)
    if mode == "auto":
        _ = (path.parents[2] / "config.yml").write_text("autoResume: true\n")
    args = ("--cwd", str(work), "-c") if mode == "continue" else ("--cwd", str(work))
    if mode in ("unrelated-option-id", "separated-id"):
        foreign = "01a1f00d-0000-7000-8000-00000000a099"
        flags = ("--append-system-prompt", foreign) if mode == "unrelated-option-id" else ("--model", "test", foreign)
        args = ("--cwd", str(work), "--continue", *flags)
    got = run(*args, LIVE_IDS=SID)
    if mode == "fresh":
        assert got.returncode == 0, got.stderr
    else:
        assert got.returncode == 3 and str(path) in got.stderr
        assert f"omp --resume {path}" in got.stderr
    assert rows.read_text() == original


def test_box_wide_dry_run_counts_without_importing(launch: Fixture, tmp_path: Path) -> None:
    _, dsn, transcript, _, rows, _ = launch
    helper = tmp_path / "dotfiles/scripts/omp-session-adopt.py"
    got = subprocess.run(
        ["/usr/bin/python3", str(helper), "all", "--session-root", str(transcript.parents[1]), "--dry-run"],
        env={"PATH": f"{tmp_path}/bin:/usr/bin:/bin", "HOME": str(transcript.parents[4]),
             "ROWS": str(rows), "OMP_SESSION_SQL_DSN_FILE": str(dsn)},
        capture_output=True, text=True, check=False, timeout=10,
    )
    assert got.returncode == 0, got.stderr
    assert json.loads(got.stdout) == {"trees": 1, "files": 2, "ready": 1, "stored": 0, "live": 0, "moved": 0, "conflicts": 0, "adopted": 0}
    assert rows.read_text() == "{}"


def test_duplicate_id_refuses_before_importing_either_tree(launch: Fixture) -> None:
    run, _, transcript, _, rows, _ = launch
    duplicate = transcript.with_name(transcript.name.replace("00-00-00-000Z", "00-00-01-000Z"))
    _ = duplicate.write_text(transcript.read_text())
    got = run("--resume", str(transcript), PI_CODING_AGENT_SESSION_DIR=str(transcript.parent))
    assert got.returncode == 3, got.stderr
    assert "duplicate session ID" in got.stderr and SID in got.stderr
    assert str(transcript) in got.stderr and str(duplicate) in got.stderr and "reconcil" in got.stderr
    assert rows.read_text() == "{}" and got.stdout == ""


@pytest.mark.parametrize("flag", ["--continue", "--resume"])
def test_unnamed_resume_can_pick_a_newer_sql_session(launch: Fixture, flag: str) -> None:
    run, _, transcript, _, rows, _ = launch
    newer = transcript.with_name("2026-12-21T00-00-01-000Z_01a1f00d-0000-7000-8000-00000000a002.jsonl")
    _ = rows.write_text(json.dumps({str(newer): transcript.stat().st_mtime_ns // 1_000_000 + 60_000}))
    got = run(flag, PI_CODING_AGENT_SESSION_DIR=str(transcript.parent))
    assert got.returncode == 0, got.stderr
    assert got.stdout.splitlines()[-1] == "1"


@pytest.mark.parametrize("flag", ["--continue", "-c", "--continue=", "-c=", "-r="])
def test_named_continue_adopts_by_id_outside_the_working_directory(launch: Fixture, flag: str) -> None:
    run, _, transcript, child, rows, _ = launch
    got = run(flag + SID) if flag.endswith("=") else run(flag, SID)
    assert got.returncode == 0, got.stderr
    assert list(cast(dict[str, int], json.loads(rows.read_text()))) == [str(child), str(transcript)]
    assert got.stdout.splitlines()[-1] == "1"


@pytest.mark.parametrize("flag", ["--continue", "--resume"])
@pytest.mark.parametrize("change", ["mtime", "size"])
def test_unnamed_resume_refuses_stale_sql_regardless_of_mtime(
    launch: Fixture, flag: str, change: str,
) -> None:
    run, _, transcript, child, rows, _ = launch
    stat = transcript.stat()
    mtime = stat.st_mtime_ns // 1_000_000
    other = transcript.with_name("2026-12-21T00-00-01-000Z_01a1f00d-0000-7000-8000-00000000a002.jsonl")
    sid = "01a1f00d-0000-7000-8000-00000000a003"
    ready = transcript.with_name(transcript.name.replace(SID, sid))
    _ = ready.write_text(transcript.read_text().replace(SID, sid))
    original = {str(transcript): mtime + (-60_000 if change == "mtime" else 30_000),
                str(child): child.stat().st_mtime_ns // 1_000_000, str(other): mtime + 60_000}
    _ = rows.write_text(json.dumps(original))
    got = run(flag, PI_CODING_AGENT_SESSION_DIR=str(transcript.parent),
              ROW_LENGTHS=json.dumps({str(transcript): stat.st_size - (change == "size")}))
    assert got.returncode == 3 and str(transcript) in got.stderr
    assert ("newer than" if change == "mtime" else "larger than") in got.stderr
    assert "omp --resume" in got.stderr and got.stdout == ""
    stored = cast(dict[str, int], json.loads(rows.read_text()))
    assert set(stored) == {*original, str(ready)}
    assert all(stored[path] == value for path, value in original.items())


@pytest.mark.parametrize("child_exists", [True, False])
def test_existing_parent_cannot_hide_local_child_changes(launch: Fixture, child_exists: bool) -> None:
    run, _, transcript, child, rows, importer = launch
    stored = {str(transcript): transcript.stat().st_mtime_ns // 1_000_000}
    if child_exists:
        stored[str(child)] = child.stat().st_mtime_ns // 1_000_000 - 60_000
    _ = rows.write_text(json.dumps(stored))
    importer.unlink()
    got = run("--resume", SID)
    assert got.returncode == 3 and str(child) in got.stderr
    assert rows.read_text() == json.dumps(stored) and got.stdout == ""


def test_private_config_resume_looks_up_original_agent_dir(launch: Fixture) -> None:
    run, _, transcript, _, rows, _ = launch
    got = run("--resume", SID, OMP_CONFIG_ROOT=str(transcript.parent / "private"),
              DOTFILES_OMP_ADOPTION_ROOT=str(transcript.parents[3]),
              DOTFILES_OMP_ADOPTION_AGENT_DIR=str(transcript.parents[2]))
    assert got.returncode == 0, got.stderr
    assert str(transcript) in cast(dict[str, int], json.loads(rows.read_text()))


def test_id_created_under_another_path_after_lookup_is_not_imported(launch: Fixture) -> None:
    run, _, transcript, _, rows, _ = launch
    alias = transcript.parent / "other" / transcript.name
    got = run("--resume", str(transcript), RACE_ROOT=str(transcript), RACE_ALIAS=str(alias), RACE_SID=SID)
    assert got.returncode == 3
    contents = cast(dict[str, int], json.loads(rows.read_text()))
    assert str(alias) in contents and str(transcript) not in contents
    assert got.stdout == ""


@pytest.mark.parametrize("account", ["", "test@project.iam.gserviceaccount.com"])
def test_opted_in_host_never_uses_files_after_runtime_reset(launch: Fixture, tmp_path: Path, account: str) -> None:
    run, dsn, transcript, _, rows, _ = launch
    dsn.unlink()
    marker = tmp_path / "config/omp/session-sql-enabled"
    marker.parent.mkdir(parents=True)
    marker.touch()
    got = run("--resume", str(transcript), XDG_CONFIG_HOME=str(marker.parents[1]), DSN_ACCOUNT=account)
    if account:
        assert got.returncode == 0, got.stderr
        assert dsn.read_text() == "postgres://test%40project.iam@127.0.0.1:5432/omp_sessions?sslmode=disable\n"
        assert got.stdout.splitlines()[0] == "sql"
    else:
        assert got.returncode != 0
        assert got.stdout == "" and rows.read_text() == "{}"
        assert "systemctl --user start omp-session-dsn.service" in got.stderr
