"""Exercise launcher configuration and adoption, with Postgres at the psql boundary."""

import fcntl
import hashlib
import json
import os
import runpy
import select
import shlex
import signal
import subprocess
from pathlib import Path
from collections.abc import Callable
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
    executable(tmp_path / "bin/systemd-run", '''#!/bin/bash
printf '%s\\n' "$@" >"$ROWS.scope"
printf '.\\n' >>"$ROWS.scope-attempts"
case "${FAIL_SCOPE:-}" in
    exit) echo 'Failed to request invocation ID for unit: Connection timed out' >&2; exit 1 ;;
    hang) exec sleep 30 ;;
esac
while [[ "$1" != -- ]]; do shift; done
shift
exec "$@"
''')
    executable(tmp_path / "bin/curl", '#!/bin/sh\n[ -n "$DSN_ACCOUNT" ] && printf "%s\\n" "$DSN_ACCOUNT"\n')
    executable(scripts / "omp-session-live", '''#!/bin/bash
printf '%s\\n' "${1:-}" >>"$ROWS.live-checks"
if [[ "${1:-}" == --list ]]; then
    [[ -z ${CENSUS_FAIL:-} ]] || exit 3
    [[ "${OMP_SESSION_IMPORT_SCOPE:-}" == 1 ]] && printf '%s\\n' in-scope >"$ROWS.census"
    [[ -z ${LIVE_IDS:-} ]] || printf '%s\\n' "$LIVE_IDS"
    exit 0
fi
[[ -n ${HELD:-} ]] && printf "42\\tomp\\n"
''')
    executable(tmp_path / "bin/omp", '''#!/bin/bash
printf '%s\\n' "${OMP_SESSION_STORAGE:-files}" "${OMP_SESSION_SQL_DSN_FILE:-none}" "${OMP_SESSION_SQL_CREATE_TABLE:-unset}" "${OMP_SESSION_EXCLUSIVE:-unset}"
printf '%s\\0' "$@" >"$ROWS.argv"
''')
    executable(tmp_path / "bin/psql", '''#!/usr/bin/python3
import hashlib, json, os, re, sys
from pathlib import Path
table = Path(os.environ['ROWS'])
if '-Xq' in sys.argv:
    import stat
    with table.with_name('spool-events').open('a') as events:
        events.write(f"database input is a regular file: {stat.S_ISREG(os.fstat(0).st_mode)}\\n")
scripts = [sys.argv[i + 1] for i, arg in enumerate(sys.argv) if arg == '-f']
query = ''.join(sys.stdin.read() if name == '-' else Path(name).read_text() for name in scripts)
if '-XqAt' in sys.argv and os.environ.get('STARTUP_FAILURE'):
    attempts = table.with_suffix('.attempts')
    count = 1 + (int(attempts.read_text()) if attempts.exists() else 0)
    attempts.write_text(str(count))
    if count <= int(os.environ['STARTUP_FAILURE']):
        message = os.environ.get('FAILURE_TEXT', 'instance closed the connection')
        print('psql: error: ' + message, file=sys.stderr)
        sys.exit(2)
rows = json.loads(table.read_text())
if 'SELECT json_build_array' in query and 'sha256(' not in query:
    with table.with_name('reads.log').open('a') as log:
        log.write(json.dumps(query) + '\\n')
if 'INSERT INTO public.omp_session_files' in query:
    inserts = [(path.replace("''", "'"), mtime) for path, mtime in re.findall(
        r"\\('((?:[^']|'')+)', false, (\\d+), NULL, NULL, \\d+, '\\[.*?\\]', NULL\\)", query
    )]
    assert query.count('COMMIT;') == 1 and len(inserts) > 0
    assert query.count('COPY public.omp_session_files_parts') == 1
    assert query.count('INSERT INTO public.omp_session_files (') == 1
    rows_sent = query.split(' FROM STDIN;\\n', 1)[1].split('\\\\.\\n', 1)[0]
    with table.with_name('copied.jsonl').open('a') as log:
        log.write(json.dumps(sorted({row.split('\\t', 1)[0] for row in rows_sent.splitlines()})) + '\\n')
    if os.environ.get('LOCKED_IMPORT'):
        before_dml = query[:query.index('INSERT INTO')]
        limits = {name: int(ms) for name, ms in re.findall(
            r"SET LOCAL (\\w+_timeout) = '(\\d+)ms';", before_dml
        )}
        if (limits.keys() != {'statement_timeout', 'idle_in_transaction_session_timeout', 'lock_timeout'}
                or limits['statement_timeout'] != limits['idle_in_transaction_session_timeout']
                or not 0 < limits['lock_timeout'] <= min(3000, limits['statement_timeout'])
                or not 0 < limits['statement_timeout'] <= 300_001):
            sys.exit(4)
        print('psql:/dev/fd/4:12: ERROR:  55P03', file=sys.stderr)
        sys.exit(3)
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
elif 'UNION ALL SELECT to_json(i.session_id)' in query:
    for path in rows:
        sid = Path(path).stem.rsplit("_", 1)[-1]
        if "'" + path + "'" in query:
            print(json.dumps(path))
        if "'" + sid + "'" in query and os.environ.get("UNINDEXED_ID") != sid:
            print(json.dumps(sid))
elif 'right(f.path, 43)' in query:
    for path in rows:
        if "'" + path[-43:] + "'" in query:
            print(json.dumps(Path(path).stem.rsplit("_", 1)[-1]))
elif match := re.search(r"WHERE i.session_id (LIKE|=) '([0-9a-f-]+)%?'", query):
    for path in rows:
        sid = Path(path).stem.rsplit("_", 1)[-1]
        if (sid.startswith(match[2]) if match[1] == 'LIKE' else sid == match[2]):
            print(json.dumps(path))
elif 'SELECT json_build_array(path, start_offset, total_bytes, content)' in query:
    contents = json.loads(os.environ["ROW_CONTENTS"])
    for path, data in sorted(contents.items()):
        if path in rows:
            cut = len(data) // 2
            total = len(data.encode())
            print(json.dumps([path, 0, total, data[:cut]]))
            print(json.dumps([path, len(data[:cut].encode()), total, data[cut:]]))
elif "sha256(" in query:
    contents = json.loads(os.environ.get("ROW_CONTENTS", "{}"))
    for path, prefix in re.findall(r"\\('((?:[^']|'')+)', (\\d+)::bigint\\)", query):
        path = path.replace("''", "'")
        if path in rows:
            data = contents[path].encode() if path in contents else Path(path).read_bytes()
            if path == os.environ.get("UNVERIFIED_PATH"):
                print(json.dumps([path, len(data), None]))
                continue
            cut = data[:int(prefix)]
            print(json.dumps([path, len(data),
                              [[0, len(cut), hashlib.sha256(cut).hexdigest()]] if cut else []]))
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
import hashlib
from pathlib import Path
import os
PINNED_SETTINGS = ("SET LOCAL search_path = pg_catalog, pg_temp;\\n"
                   "SET LOCAL restrict_nonsystem_relation_kind = 'view, foreign-table';\\n"
                   "SET LOCAL row_security = off;\\n")
def header_session_id(path):
    return json.loads(Path(path).read_text().splitlines()[0])["id"]
def title_of(head):
    return None, None
# The importer's own signature. Like the importer, it writes each COPY row under `stage`, and its
# statements around the COPY (moving the rows to `store`, then COMMIT) are not the adopter's to send.
def write_import_script_with_parts(fh, path, size, mtime_ms, stage, store=None, copy=None, limit=None,
                                   ctime_ns=None, *, source=None, check_send=None, before_commit=None):
    assert size == Path(path).stat().st_size
    with Path(os.environ["ROWS"]).with_name("spool-events").open("a") as events:
        events.write("prepared transcript\\n")
    fh.write("BEGIN ISOLATION LEVEL REPEATABLE READ;\\n")
    fh.write("COPY public.omp_session_files_parts (path, start_offset, content) FROM STDIN;\\n")
    if size:
        fh.write(f"{stage}\\t0\\tfixture\\n")
    fh.write("\\\\.\\n")
    fh.write(f"UPDATE public.omp_session_files_parts SET path = '{store or path}' WHERE path = '{stage}';\\n")
    fh.write("COMMIT;\\n")
    raw = Path(path).read_bytes()
    stored = raw.replace(bytes(1), b"\\\\u0000")
    digest = hashlib.sha256(stored).hexdigest()
    return digest, len(stored), raw.count(bytes(1)), [(0, len(stored), digest)] if size else []
''')
    env = {
        "PATH": f"{tmp_path}/bin:/usr/bin:/bin", "HOME": str(home),
        "XDG_RUNTIME_DIR": str(runtime), "AGENT_SESSION_NVME_HOME": str(tmp_path / "nvme"),
        "DOTFILES_DIR": str(scripts.parent), "ROWS": str(rows),
        "PI_CODING_AGENT_SESSION_DIR": str(transcript.parent),
    }

    def run(*args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        timeout = float(extra.pop("FIXTURE_TIMEOUT", "10"))
        command = [str(DOTFILES / "scripts/agent-session"), "omp", *args]
        if args and args[0] == "check-tree":
            command = ["/usr/bin/python3", str(scripts / "omp-session-adopt.py"), "adopt", *args[1:]]
            extra["OMP_SESSION_SQL_DSN_FILE"] = str(dsn)
        elif args and args[0] in {"stored", "record-audited"}:
            command = ["/usr/bin/python3", str(scripts / "omp-session-adopt.py"), *args]
            extra["OMP_SESSION_SQL_DSN_FILE"] = str(dsn)
        return subprocess.run(command, cwd=tmp_path, env=env | extra,
                              capture_output=True, text=True, timeout=timeout)

    return run, dsn, transcript, child, rows, importer


def test_tree_is_prepared_before_sql_starts(launch: Fixture) -> None:
    run, _, transcript, _, rows, _ = launch
    got = run("check-tree", str(transcript))
    assert got.returncode == 0, got.stderr
    assert rows.with_name("spool-events").read_text().splitlines() == [
        "prepared transcript", "prepared transcript", "database input is a regular file: True",
    ]


@pytest.mark.parametrize("command", ["check-tree", "--resume"])
def test_import_sends_each_files_parts_under_its_own_path(launch: Fixture, command: str) -> None:
    """The importer writes its COPY rows under the `stage` it is given, and the adopter's manifest and
    checks read each file's parts under the file's own path: the adopter passes that path as `stage`."""
    run, _, transcript, child, rows, _ = launch
    got = run(command, str(transcript))
    assert got.returncode == 0, got.stderr
    copied = [json.loads(line) for line in rows.with_name("copied.jsonl").read_text().splitlines()]
    assert copied == [sorted([str(transcript), str(child)])]
    assert set(cast(dict[str, int], json.loads(rows.read_text()))) == {str(transcript), str(child)}


def test_import_sets_server_deadlines_before_dml_and_reports_lock_timeout(launch: Fixture) -> None:
    run, _, transcript, _, rows, _ = launch
    got = run("check-tree", str(transcript), LOCKED_IMPORT="1")
    assert got.returncode == 3 and str(transcript) in got.stderr
    assert "SQL session store lock timed out" in got.stderr
    assert rows.read_text() == "{}"
    assert not (transcript.parents[3] / "session-adoptions-v1").exists()


def test_import_uses_a_weighted_user_scope(launch: Fixture) -> None:
    run, _, transcript, _, rows, _ = launch
    got = run("check-tree", str(transcript))
    assert got.returncode == 0, got.stderr
    scope = rows.with_suffix(".json.scope")
    assert scope.is_file(), "import did not start a transient user scope"
    assert scope.read_text().splitlines()[:5] == ["--user", "--scope", "--quiet", "-p", "CPUWeight=1000"]
    assert rows.with_suffix(".json.census").read_text().strip() == "in-scope"


@pytest.mark.parametrize("message", ["instance closed the connection", "FATAL: no more connections allowed"])
def test_startup_retries_transient_reads(launch: Fixture, message: str) -> None:
    run, _, _, _, rows, _ = launch
    got = run("-c", FAILURE_TEXT=message, STARTUP_FAILURE="2")
    assert got.returncode == 0, got.stderr
    assert int(rows.with_suffix(".attempts").read_text()) >= 3


def test_sql_retries_timed_out_read_with_load_scaled_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    adopter = runpy.run_path(str(DOTFILES / "scripts/omp-session-adopt.py"))
    read = cast("Callable[[str, str], list[str]]", adopter["sql"])

    def affinity(_pid: int) -> set[int]:
        return set(range(8))

    monkeypatch.setattr(os, "sched_getaffinity", affinity)
    monkeypatch.setattr(os, "getloadavg", lambda: (16, 16, 16))
    budgets: list[tuple[object, object]] = []

    def run(args: list[str], *, timeout: float, env: dict[str, str],
            **_kwargs: object) -> subprocess.CompletedProcess[str]:
        budgets.append((timeout, env["PGCONNECT_TIMEOUT"]))
        if len(budgets) == 1:
            raise subprocess.TimeoutExpired(args, timeout)
        if len(budgets) == 2:
            return subprocess.CompletedProcess(args, 2, "", "psql: timeout expired")
        return subprocess.CompletedProcess(args, 0, "ready\n", "")

    monkeypatch.setattr(subprocess, "run", run)
    assert read("fixture", "SELECT 'ready';") == ["ready"]
    assert budgets == [(120, "120")] * 3


@pytest.mark.parametrize(("failure", "attempts"), [("closed", 3), ("auth", 1), ("census", 0)])
def test_startup_refusal_prints_exact_retry_command(
    launch: Fixture, tmp_path: Path, failure: str, attempts: int,
) -> None:
    run, _, transcript, _, rows, _ = launch
    args = ("--resume", str(transcript), "--model", "fixture model")
    env = {
        "closed": {"STARTUP_FAILURE": "9"},
        "auth": {"STARTUP_FAILURE": "9", "FAILURE_TEXT": "FATAL: password authentication failed"},
        "census": {"CENSUS_FAIL": "1"},
    }[failure]
    got = run(*args, **env)
    calls = rows.with_suffix(".attempts")
    assert (int(calls.read_text()) if calls.exists() else 0) == attempts
    assert got.returncode == 3 and not rows.with_suffix(".json.argv").exists()
    assert "session was not started" in got.stderr
    retry = shlex.split(got.stderr.partition("Retry with:\n")[2])
    assert retry[:5] == ["cd", "--", str(tmp_path), "&&", "env"]
    assert retry[-(len(args) + 1):] == ["omp", *args]
    assert f"PI_CODING_AGENT_SESSION_DIR={transcript.parent}" in retry
    assert rows.with_suffix(".json.scope-attempts").read_text().splitlines() == ["."]
    assert "CPUWeight scope unavailable" not in got.stderr


def test_retry_replays_command_local_session_directory(launch: Fixture, tmp_path: Path) -> None:
    run, dsn, transcript, child, rows, _ = launch
    custom = tmp_path / "outside 'default buckets'"
    _ = transcript.parent.rename(custom)
    config = "first overlay:second 'overlay'"
    refused = run("--resume", SID, PI_CODING_AGENT_SESSION_DIR=str(custom), OMP_CONTEXT="personal",
                  PI_CONFIG_FILES=config, CENSUS_FAIL="1")
    assert refused.returncode == 3 and not rows.with_suffix(".json.argv").exists()
    retry = refused.stderr.partition("Retry with:\n")[2]
    shim = tmp_path / "shims/omp"
    executable(shim, f'#!/bin/bash\nexec {shlex.quote(str(DOTFILES / "scripts/agent-session"))} omp "$@"\n')
    replay = subprocess.run(
        ["/bin/bash", "-c", retry], cwd=tmp_path.parent, capture_output=True, text=True, timeout=10,
        env={"PATH": f"{shim.parent}:{tmp_path}/bin:/usr/bin:/bin", "HOME": str(tmp_path / "home"),
             "DOTFILES_DIR": str(tmp_path / "dotfiles"), "XDG_RUNTIME_DIR": str(dsn.parents[1]),
             "ROWS": str(rows)},
    )
    assert replay.returncode == 0, replay.stderr
    assert set(cast(dict[str, int], json.loads(rows.read_text()))) == {
        str(custom / transcript.name), str(custom / child.relative_to(transcript.parent)),
    }
    assert {"env", f"PI_CODING_AGENT_SESSION_DIR={custom}", "OMP_CONTEXT=personal",
            f"PI_CONFIG_FILES={config}"} <= set(shlex.split(retry))


@pytest.mark.parametrize("source", ["", ".omp-src"])
def test_retry_of_a_private_launch_replays_its_source_config_dir(
    launch: Fixture, source: str,
) -> None:
    # The private shim launch names its scratch root in PI_CONFIG_DIR, which omp 19.9 reads; the
    # retry must name the launch's own directory, not the scratch one.
    run, _, transcript, _, _, _ = launch
    refused = run("--resume", str(transcript), CENSUS_FAIL="1", PI_CONFIG_DIR="../scratch/omp-checkout-x",
                  DOTFILES_OMP_ADOPTION_ROOT="", DOTFILES_OMP_ADOPTION_AGENT_DIR="",
                  DOTFILES_OMP_ADOPTION_CONFIG_DIR=source)
    assert "Retry with:" in refused.stderr, refused.stderr
    retry = shlex.split(refused.stderr.partition("Retry with:\n")[2])
    assigned: dict[str, str] = {}
    for word in retry[retry.index("env") + 1:]:
        if "=" not in word:
            break
        key, value = word.split("=", 1)
        assigned[key] = value  # env applies its assignments in order: the last one wins
    assert assigned["PI_CONFIG_DIR"] == source
    assert assigned["OMP_CONFIG_ROOT"] == ""


@pytest.mark.parametrize("source", ["", ".omp-src"])
def test_adoption_reads_the_source_config_dir_of_a_private_launch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str,
) -> None:
    agent_dir = cast(Callable[..., Path], runpy.run_path(str(DOTFILES / "scripts/omp-session-adopt.py"))["agent_dir"])
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("OMP_CONFIG_ROOT", "PI_CODING_AGENT_DIR", "OMP_PROFILE", "PI_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "no-data"))
    monkeypatch.setenv("PI_CONFIG_DIR", "../scratch/omp-checkout-x")
    monkeypatch.setenv("DOTFILES_OMP_ADOPTION_ROOT", "")
    monkeypatch.setenv("DOTFILES_OMP_ADOPTION_AGENT_DIR", "")
    monkeypatch.setenv("DOTFILES_OMP_ADOPTION_CONFIG_DIR", source)
    assert agent_dir(None, adoption=True) == tmp_path / (source or ".omp") / "agent"
    assert agent_dir(None) == tmp_path / "../scratch/omp-checkout-x" / "agent"


@pytest.mark.parametrize("scan_cost", [100, 150])
def test_named_and_candidate_censuses_share_one_budget(
    launch: Fixture, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], scan_cost: int,
) -> None:
    _, dsn, transcript, _, rows, _ = launch
    tmp_path = rows.parent
    other = transcript.with_name(transcript.name.replace(SID, "01a1f00d-0000-7000-8000-00000000a003"))
    _ = other.write_text(transcript.read_text().replace(SID, "01a1f00d-0000-7000-8000-00000000a003"))
    for key, value in {
        "PATH": f"{tmp_path}/bin:/usr/bin:/bin", "HOME": str(tmp_path / "home"),
        "ROWS": str(rows), "OMP_SESSION_SQL_DSN_FILE": str(dsn), "OMP_SESSION_IMPORT_SCOPE": "1",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("sys.argv", ["omp-session-adopt.py", "prepare", "--session-dir", str(transcript.parent),
                                    "--include", str(transcript), "--include", str(other), str(tmp_path)])
    adopter = runpy.run_path(str(tmp_path / "dotfiles/scripts/omp-session-adopt.py"))
    main = cast("Callable[[], int]", adopter["main"])
    main.__globals__["host_check_timeout"] = lambda: 300
    clock = 0.0
    budgets: list[float] = []
    real_run = cast("Callable[..., subprocess.CompletedProcess[str]]", subprocess.run)

    def monotonic() -> float:
        return clock

    def run_census(argv: list[str], *, timeout: float, **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal clock
        if Path(argv[0]).name != "omp-session-live":
            return real_run(argv, timeout=timeout, **kwargs)
        budgets.append(timeout)
        clock += scan_cost
        return subprocess.CompletedProcess(argv, 0 if argv[1] == "--list" else 1, "", "")

    monkeypatch.setattr("time.monotonic", monotonic)
    monkeypatch.setattr(subprocess, "run", run_census)
    status = main()
    if scan_cost == 150:
        assert status == 3 and rows.read_text() == "{}"
        assert budgets == [300, 150]
        assert "host census timed out" in capsys.readouterr().err
    else:
        assert status == 0
        assert budgets[:3] == [300, 200, 100]
        assert budgets[3:] == [300]



def test_host_check_timeout_scales_with_load_and_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    adopter = runpy.run_path(str(DOTFILES / "scripts/omp-session-adopt.py"))
    timeout = cast("Callable[[], float]", adopter["host_check_timeout"])

    def affinity(_pid: int) -> set[int]:
        return set(range(8))

    monkeypatch.setattr(os, "sched_getaffinity", affinity)
    for load, expected in ((1, 60), (16, 120), (80, 300)):
        monkeypatch.setattr(os, "getloadavg", lambda value=load: (value, value, value))
        assert timeout() == expected


@pytest.mark.parametrize("failure", ["exit", "hang"])
def test_scope_startup_failure_retries_then_imports_without_scope(launch: Fixture, failure: str) -> None:
    run, _, transcript, _, rows, _ = launch
    got = run("-c", FAIL_SCOPE=failure)
    assert got.returncode == 0, got.stderr
    assert rows.with_suffix(".json.scope-attempts").read_text().splitlines() == [".", "."]
    assert "CPUWeight scope unavailable" in got.stderr
    assert str(transcript) in cast(dict[str, int], json.loads(rows.read_text()))


@pytest.mark.parametrize("stop", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP, None])
def test_stalled_serialization_cancels_without_leaving_spool(tmp_path: Path, stop: signal.Signals | None) -> None:
    spool = tmp_path / "spool"
    spool.mkdir()
    root = tmp_path / f"fixture_{SID}.jsonl"
    _ = root.write_text('{"type":"session","id":"' + SID + '"}\n')
    fixture = '''
import runpy, sys, time
from pathlib import Path
from types import SimpleNamespace

module = runpy.run_path(sys.argv[1])
fn = module["import_tree"]
fn.__globals__["import_timeout"] = lambda _: float(sys.argv[3])
path = Path(sys.argv[2])
def serialize(stream, path, size, mtime_ms, stage, store=None, copy=None, limit=None,
              ctime_ns=None, *, source=None, check_send=None, before_commit=None):
    stream.write("COPY fixture FROM STDIN;\\\\n")
    stream.write("private transcript bytes" * 100000 + "\\\\n")
    print("serializer stalled", flush=True)
    time.sleep(5)
    stream.write("\\\\\\\\.\\\\n")
    return "unused", size, 0, []
fixture = SimpleNamespace(PINNED_SETTINGS="", header_session_id=lambda _: path.stem.rsplit("_", 1)[1],
                          title_of=lambda _: (None, None), write_import_script_with_parts=serialize)
try:
    fn("postgres://unused", path, {path: path.stat()}, {}, {}, fixture)
except module["Refusal"] as error:
    print(error, file=sys.stderr)
    sys.exit(3)
'''
    with subprocess.Popen(
        ["/usr/bin/python3", "-c", fixture, str(DOTFILES / "scripts/omp-session-adopt.py"), str(root),
         "0.5" if stop is None else "20"],
        env={**os.environ, "TMPDIR": str(spool)}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as proc:
        assert proc.stdout is not None
        try:
            ready, _, _ = select.select([proc.stdout], [], [], 15)
            assert ready and cast(str, proc.stdout.readline()).strip() == "serializer stalled"
            if stop is not None:
                proc.send_signal(stop)
            _, stderr = proc.communicate(timeout=1.8)
            assert proc.returncode != 0
            if stop is None:
                assert proc.returncode == 3 and "size-scaled deadline" in stderr
            assert not list(spool.iterdir())
        finally:
            if proc.returncode is None:
                proc.kill()
                _ = proc.wait()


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
    assert got.stdout.splitlines() == ["files", "none", "unset", "1"]


def test_obsolete_storage_list_does_not_override_the_runtime_dsn(launch: Fixture, tmp_path: Path) -> None:
    run, dsn, transcript, child, rows, _ = launch
    obsolete = tmp_path / "home/.config/agent-session/file-storage-sessions"
    obsolete.parent.mkdir(parents=True)
    _ = obsolete.write_text(SID + "\n")
    obsolete.chmod(0o600)
    got = run("--resume", SID)
    assert got.returncode == 0, got.stderr
    assert got.stdout.splitlines() == ["sql", str(dsn), "0", "1"]
    assert set(json.loads(rows.read_text())) == {str(child), str(transcript)}


def test_adopt_ignores_jsonl_in_artifact_directories(launch: Fixture) -> None:
    run, _, transcript, child, rows, _ = launch
    tree = transcript.with_suffix("")
    for directory in ("LoCaL/nested", "sub/BTW-History", "annotation-drafts", "sub/URL-SEARCH", "CaRrY"):
        artifact = tree / directory / "event.jsonl"
        artifact.parent.mkdir(parents=True)
        artifact.touch()
    result = run("check-tree", str(transcript))
    assert result.returncode == 0, result.stderr
    assert set(json.loads(rows.read_text())) == {str(transcript), str(child)}


@pytest.mark.parametrize("boxed", [False, True], ids=["host", "box"])
def test_named_empty_root_refuses_before_running_omp(launch: Fixture, boxed: bool) -> None:
    run, _, transcript, _, rows, _ = launch
    _ = transcript.write_bytes(b"")
    result = run("--resume", SID, **({"AGENTBOX_BOX": "1"} if boxed else {}))
    assert result.returncode == 3 and "empty" in result.stderr
    assert str(transcript) in result.stderr and not result.stdout
    assert json.loads(rows.read_text()) == {}


@pytest.mark.parametrize("boundary", ["tree scan", "move marker"])
def test_unnamed_tree_read_failure_does_not_stop_the_next_import(
    launch: Fixture, monkeypatch: pytest.MonkeyPatch, boundary: str,
) -> None:
    _, dsn, transcript, child, rows, _ = launch
    other_id = "01a1f00d-0000-7000-8000-00000000a003"
    other = transcript.with_name(transcript.name.replace(SID, other_id))
    _ = other.write_text(transcript.read_text().replace(SID, other_id))
    env = {"PATH": f"{rows.parent}/bin:/usr/bin:/bin", "HOME": str(rows.parent / "home"),
           "ROWS": str(rows), "OMP_SESSION_SQL_DSN_FILE": str(dsn), "OMP_SESSION_IMPORT_SCOPE": "1"}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    namespace = runpy.run_path(str(rows.parent / "dotfiles/scripts/omp-session-adopt.py"))
    prepare = cast("Callable[..., dict[str, int]]", namespace["prepare"])
    inspect_tree = cast("Callable[[Path], dict[Path, os.stat_result]]", namespace["tree_stats"])

    def unreadable(path: Path) -> dict[Path, os.stat_result]:
        if path == other:
            raise PermissionError("unreadable artifact directory")
        return inspect_tree(path)

    if boundary == "tree scan":
        monkeypatch.setitem(prepare.__globals__, "tree_stats", unreadable)
    else:
        read_text = Path.read_text

        def unreadable_marker(path: Path) -> str:
            if path == other.with_suffix("") / "agentbox-moved":
                raise PermissionError("unreadable artifact directory")
            return read_text(path)

        monkeypatch.setattr(Path, "read_text", unreadable_marker)
    stats = prepare("fixture", {other: other_id, transcript: SID}, rows.parent / "moved", False, namespace["Census"]())
    assert stats["conflicts"] == stats["adopted"] == 1
    assert set(json.loads(rows.read_text())) == {str(transcript), str(child)}


@pytest.mark.parametrize("selector", ["id", "prefix", "path"])
def test_missing_row_imports_tree_before_resume(launch: Fixture, selector: str) -> None:
    run, dsn, transcript, child, rows, _ = launch
    target = {"id": SID, "prefix": SID[:8], "path": str(transcript)}[selector]
    got = run("--resume", target)
    assert got.returncode == 0, got.stderr
    assert list(cast(dict[str, int], json.loads(rows.read_text()))) == [str(child), str(transcript)]
    assert got.stdout.splitlines() == ["sql", str(dsn), "0", "1"]


@pytest.mark.parametrize("selector", ["id", "prefix", "path"])
@pytest.mark.parametrize("local_copy", [True, False], ids=["local-copy", "sql-only"])
def test_named_restart_imports_nothing_from_its_workspace(
    launch: Fixture, selector: str, local_copy: bool,
) -> None:
    run, dsn, transcript, child, rows, _ = launch
    seeded = run("check-tree", str(transcript))
    assert seeded.returncode == 0, seeded.stderr
    original = rows.read_bytes()
    events = rows.with_name("spool-events")
    before = events.read_bytes()
    if not local_copy:
        child.unlink()
        transcript.unlink()
    other_id = "01a2f00d-0000-7000-8000-00000000a003"
    other = transcript.with_name(transcript.name.replace(SID, other_id))
    _ = other.write_text('{"type":"session","id":"' + other_id + '"}\n')
    target = {"id": SID, "prefix": SID[:8], "path": str(transcript)}[selector]

    resumed = run("--resume", target)

    assert resumed.returncode == 0, resumed.stderr
    assert resumed.stdout.splitlines() == ["sql", str(dsn), "0", "1"]
    assert events.read_bytes() == before
    assert rows.read_bytes() == original


def test_named_legacy_resume_imports_only_the_requested_tree(launch: Fixture) -> None:
    run, _, transcript, child, rows, _ = launch
    other_id = "01a2f00d-0000-7000-8000-00000000a003"
    other = transcript.with_name(transcript.name.replace(SID, other_id))
    _ = other.write_text(transcript.read_text().replace(SID, other_id))

    resumed = run("--resume", SID, "--", other_id)

    assert resumed.returncode == 0, resumed.stderr
    assert set(cast(dict[str, int], json.loads(rows.read_text()))) == {str(transcript), str(child)}


@pytest.mark.parametrize(("args", "selection"), [
    (("--resume", "root", "--system-prompt", "--resume=other"), "root"),
    (("--fork", "other", "--resume", "root"), "other"),
    (("--resume", "root", "--resume"), "both"),
    (("--continue", "root"), "root"),
    (("--continue", "--model", "openai/gpt-4o", "root"), "root"),
    (("--continue=root",), "both"),
    (("--continue", "This is a prompt", "root"), "both"),
    (("--resume", "2026-12-21T00-00-00-000Z_"), "root"),
    (("launch", "--continue", "--system-prompt", "system", "root"), "root"),
    (("--continue", "--profile", "default", "root", "prompt"), "root"),
])
def test_launcher_adopts_the_session_that_omp_selects(
    launch: Fixture, args: tuple[str, ...], selection: str,
) -> None:
    run, _, transcript, child, rows, _ = launch
    other_id = "01a2f00d-0000-7000-8000-00000000a003"
    other = transcript.with_name(transcript.name.replace("00-00-00-000Z", "00-00-01-000Z").replace(SID, other_id))
    _ = other.write_text(transcript.read_text().replace(SID, other_id))
    argv = tuple(arg.replace("root", SID).replace("other", other_id) for arg in args)

    result = run(*argv)

    assert result.returncode == 0, result.stderr
    expected = {"root": {str(transcript), str(child)}, "other": {str(other)},
                "both": {str(transcript), str(child), str(other)}}
    assert set(cast(dict[str, int], json.loads(rows.read_text()))) == expected[selection]


@pytest.mark.parametrize("selector", ["flag", "env", "default"])
def test_filename_prefix_searches_only_configured_scope(launch: Fixture, selector: str) -> None:
    run, _, transcript, child, rows, _ = launch
    custom = transcript.parent / "custom"
    custom.mkdir()
    prefix = transcript.name.split("_", 1)[0] + "_"
    if selector == "flag":
        result = run("--session-dir", str(custom), "--resume", prefix)
    else:
        session_dir = str(custom) if selector == "env" else ""
        result = run("--resume", prefix, PI_CODING_AGENT_SESSION_DIR=session_dir)

    assert result.returncode == 0, result.stderr
    expected = {str(transcript), str(child)} if selector == "default" else set()
    assert set(cast(dict[str, int], json.loads(rows.read_text()))) == expected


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


def test_newer_mtime_alone_does_not_block_identical_transcript(launch: Fixture) -> None:
    run, _, transcript, child, rows, _ = launch
    stored_ms = transcript.stat().st_mtime_ns // 1_000_000
    _ = rows.write_text(json.dumps({str(transcript): stored_ms,
                                    str(child): child.stat().st_mtime_ns // 1_000_000}))
    os.utime(transcript, ns=(transcript.stat().st_atime_ns, (stored_ms + 30_000) * 1_000_000))
    got = run("check-tree", str(transcript))
    assert got.returncode == 0, got.stderr


def test_missing_importer_blocks_resume(launch: Fixture) -> None:
    run, _, _, _, rows, importer = launch
    importer.unlink()
    got = run("--resume", SID)
    assert got.returncode != 0
    assert "importer missing at" in got.stderr and "install the session store's importer" in got.stderr
    assert rows.read_text() == "{}"
    assert got.stdout == ""


def test_sql_only_resume_sets_exclusive(launch: Fixture) -> None:
    run, dsn, transcript, *_ = launch
    transcript.unlink()
    got = run("--resume", SID)
    assert got.returncode == 0, got.stderr
    assert got.stdout.splitlines() == ["sql", str(dsn), "0", "1"]



# An importer from before 2026-12-25: PINNED_BEGIN, and a part writer of four arguments that writes each
# COPY row under the file's path.
LEGACY_IMPORTER = """
PINNED_BEGIN = "BEGIN;\\n" + PINNED_SETTINGS
del PINNED_SETTINGS
_current_writer = write_import_script_with_parts
def write_import_script_with_parts(fh, path, size, mtime_ms):
    return _current_writer(fh, path, size, mtime_ms, path)
"""


@pytest.mark.parametrize("command", ["check-tree", "--resume"])
def test_an_importer_from_before_stage_still_adopts(launch: Fixture, command: str) -> None:
    """Main's adopter works with the importer from before 2026-12-25, so this one does too: a machine
    whose importer is not updated yet needs no reinstall by hand."""
    run, _, transcript, child, rows, importer = launch
    _ = importer.write_text(importer.read_text() + LEGACY_IMPORTER)
    got = run(command, str(transcript))
    assert got.returncode == 0, got.stderr
    copied = [json.loads(line) for line in rows.with_name("copied.jsonl").read_text().splitlines()]
    assert copied == [sorted([str(transcript), str(child)])]
    assert set(cast(dict[str, int], json.loads(rows.read_text()))) == {str(transcript), str(child)}


@pytest.mark.parametrize("command", ["check-tree", "--resume"])
@pytest.mark.parametrize("shape", ["without-part-fingerprints", "stage-without-settings",
                                   "four-arguments-without-begin", "fails-to-load"])
def test_an_importer_of_neither_shape_is_refused(launch: Fixture, shape: str, command: str) -> None:
    run, _, transcript, _, rows, importer = launch
    current = importer.read_text()
    old = {
        "without-part-fingerprints": current.replace("def write_import_script_with_parts(", "def write_import_script("),
        "stage-without-settings": current + "\ndel PINNED_SETTINGS\n",
        "four-arguments-without-begin": current + (
            "\ndef write_import_script_with_parts(fh, path, size, mtime_ms):\n"
            + "    raise AssertionError('the adopter used a part writer without its pinned settings')\n"),
        "fails-to-load": "import omp_session_adopt_test_missing_module\n" + current,
    }[shape]
    _ = importer.write_text(old)
    got = run(command, str(transcript))
    assert got.returncode == 3 and "reinstall" in got.stderr, got.stderr
    assert "Traceback" not in got.stderr, got.stderr
    assert not got.stdout and json.loads(rows.read_text()) == {}


def test_plain_launch_skips_adoption_that_continue_requires(launch: Fixture) -> None:
    run, dsn, _, _, rows, _ = launch
    argv = rows.with_suffix(".json.argv")
    live_checks = rows.with_suffix(".json.live-checks")

    plain = run(CENSUS_FAIL="1")
    assert plain.returncode == 0, plain.stderr
    assert plain.stdout.splitlines() == ["sql", str(dsn), "0", "1"]
    assert argv.read_bytes() == b"\0"
    assert not live_checks.exists()
    assert not rows.with_name("reads.log").exists()
    assert rows.read_text() == "{}"
    assert "Retry with:" not in plain.stderr

    argv.unlink()
    continued = run("-c", CENSUS_FAIL="1")
    assert continued.returncode == 3, continued.stderr
    assert "--list" in live_checks.read_text().splitlines()
    assert "Retry with:" in continued.stderr
    assert not argv.exists()


@pytest.mark.parametrize("args", [
    ("--continue",), ("-c",), ("--resume",), ("-r",), ("--resume=",),
    ("--continue", "--model", "openai/gpt-4o"),
])
def test_resume_adopts_the_working_directory_before_omp(launch: Fixture, args: tuple[str, ...]) -> None:
    run, _, transcript, child, rows, _ = launch
    other = transcript.with_name(transcript.name.replace(SID, "01a1f00d-0000-7000-8000-00000000a003"))
    _ = other.write_text(transcript.read_text().replace(SID, "01a1f00d-0000-7000-8000-00000000a003"))
    got = run(*args, PI_CODING_AGENT_SESSION_DIR=str(transcript.parent))
    assert got.returncode == 0, got.stderr
    assert got.stdout.splitlines()[-1] == "1"
    assert set(cast(dict[str, int], json.loads(rows.read_text()))) == {str(transcript), str(child), str(other)}
    preflight, refresh = (cast(str, json.loads(line)) for line in rows.with_name("reads.log").read_text().splitlines())
    assert str(child) in preflight
    assert str(transcript) not in preflight and str(other) not in preflight
    refreshed_roots = [path for path in (transcript, other) if str(path) in refresh]
    assert len(refreshed_roots) == 1
    assert (str(child) in refresh) == (refreshed_roots[0] == transcript)


@pytest.mark.parametrize(("flag", "filename", "contents"), [
    ("-c", "plan.md", "# A prompt, not a transcript\n"),
    ("--continue", "empty.jsonl", ""),
])
def test_continue_accepts_a_path_as_prompt_text(
    launch: Fixture, tmp_path: Path, flag: str, filename: str, contents: str,
) -> None:
    run, dsn, transcript, child, rows, _ = launch
    prompt_path = tmp_path / "docs" / filename
    prompt_path.parent.mkdir()
    _ = prompt_path.write_text(contents)
    prompt = f"docs/{filename}"
    got = run(flag, prompt)
    assert got.returncode == 0, got.stderr
    assert got.stdout.splitlines() == ["sql", str(dsn), "0", "1"]
    assert rows.with_suffix(".json.argv").read_bytes().split(b"\0")[:-1] == [flag.encode(), prompt.encode()]
    assert set(json.loads(rows.read_text())) == {str(transcript), str(child)}


def test_live_file_session_is_not_adopted(launch: Fixture) -> None:
    run, _, transcript, _, rows, _ = launch
    got = run("-c", PI_CODING_AGENT_SESSION_DIR=str(transcript.parent), LIVE_IDS=SID)
    assert got.returncode == 0, got.stderr
    assert got.stdout.splitlines()[-1] == "1"
    assert rows.read_text() == "{}"
    got = run("-c", PI_CODING_AGENT_SESSION_DIR=str(transcript.parent))
    assert got.returncode == 0, got.stderr
    assert str(transcript) in cast(dict[str, int], json.loads(rows.read_text()))


def test_newer_sql_row_is_not_overwritten_when_launching(launch: Fixture) -> None:
    run, _, transcript, _, rows, _ = launch
    sid = "01b1f00d-0000-7000-8000-00000000a003"
    ready = transcript.with_name(transcript.name.replace(SID, sid))
    _ = ready.write_text(transcript.read_text().replace(SID, sid))
    stored = transcript.stat().st_mtime_ns // 1_000_000 + 30_000
    _ = rows.write_text(json.dumps({str(transcript): stored}))
    for _ in range(2):
        got = run("-c", PI_CODING_AGENT_SESSION_DIR=str(transcript.parent))
        assert got.returncode == 0, got.stderr
        contents = cast(dict[str, int], json.loads(rows.read_text()))
        assert set(contents) == {str(transcript), str(ready)}
        assert contents[str(transcript)] == stored


@pytest.mark.parametrize("selector", ["prefix", "id", "path", "separated-id", "attached-continue"])
def test_explicit_selector_adopts_an_old_tree_across_buckets(launch: Fixture, selector: str) -> None:
    run, _, transcript, child, rows, _ = launch
    old = transcript.stat().st_mtime_ns - 30 * 86_400 * 1_000_000_000
    os.utime(transcript, ns=(old, old))
    target = SID[:8] if selector == "prefix" else str(transcript) if selector == "path" else SID
    args = {
        "separated-id": ("--continue", "--model", "anthropic/claude-opus-5-5", target),
        "attached-continue": (f"--continue={target}",),
    }.get(selector, ("--resume", target))
    got = run(*args, PI_CODING_AGENT_SESSION_DIR="")
    assert got.returncode == 0, got.stderr
    assert set(cast(dict[str, int], json.loads(rows.read_text()))) == {str(transcript), str(child)}
    assert rows.with_suffix(".json.argv").read_bytes().split(b"\0")[:-1] == [arg.encode() for arg in args]


def test_background_adoption_only_imports_recent_trees(launch: Fixture) -> None:
    run, _, transcript, _, rows, _ = launch
    old = transcript.stat().st_mtime_ns - 15 * 86_400 * 1_000_000_000
    os.utime(transcript, ns=(old, old))
    sid = "01b1f00d-0000-7000-8000-00000000a003"
    recent = transcript.with_name(transcript.name.replace(SID, sid))
    _ = recent.write_text(transcript.read_text().replace(SID, sid))
    got = run("-c")
    assert got.returncode == 0, got.stderr
    assert set(cast(dict[str, int], json.loads(rows.read_text()))) == {str(recent)}
    assert transcript.is_file()


def test_missing_explicit_tree_reports_the_import_command(launch: Fixture) -> None:
    run, _, _, _, _, _ = launch
    target = "01b1f00d-0000-7000-8000-00000000a088"
    got = run("--resume", target, PI_CODING_AGENT_SESSION_DIR="")
    assert "not found" in got.stderr and f"omp-session-adopt.py adopt {target}" in got.stderr


@pytest.mark.parametrize("args", [("-p", "--", "write a summary"), ("--no-session",), ("--fresh",)])
def test_fresh_launch_does_not_adopt_or_block_on_legacy_conflict(launch: Fixture, args: tuple[str, ...]) -> None:
    run, _, transcript, _, rows, _ = launch
    original = json.dumps({str(transcript): 1})
    _ = rows.write_text(original)
    got = run(*args, PI_CODING_AGENT_SESSION_DIR=str(transcript.parent))
    assert got.returncode == 0, got.stderr
    assert rows.read_text() == original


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


@pytest.mark.parametrize("same_content", [False, True])
@pytest.mark.parametrize("mtime_delta", [0, 1_000])
def test_equal_size_requires_identical_contents(launch: Fixture, same_content: bool, mtime_delta: int) -> None:
    run, _, transcript, child, rows, _ = launch
    contents = transcript.read_text()
    other = contents if same_content else contents.replace('"session"', '"Session"')
    assert len(contents) == len(other)
    original = json.dumps({str(path): path.stat().st_mtime_ns // 1_000_000 + mtime_delta
                           for path in (transcript, child)})
    _ = rows.write_text(original)
    got = run("check-tree", str(transcript),
              ROW_LENGTHS=json.dumps({str(path): path.stat().st_size for path in (transcript, child)}),
              ROW_CONTENTS=json.dumps({str(transcript): other, str(child): child.read_text()}))
    if same_content:
        assert got.returncode == 0, got.stderr
    else:
        assert got.returncode == 3 and str(transcript) in got.stderr and "content differs" in got.stderr
        assert got.stdout == ""
    assert rows.read_text() == original


@pytest.mark.parametrize("selector", ["id", "prefix", "path"])
@pytest.mark.parametrize("change", ["root", "child", "stored-only-child", "artifact-rows", "local-only-empty",
                                    "identical", "prefix", "tree-prefixes", "divergent-prefix", "local-longer"])
def test_named_resume_requires_matching_stored_tree(launch: Fixture, selector: str, change: str) -> None:
    run, _, transcript, child, rows, _ = launch
    sql_contents = {str(path): path.read_text() for path in (transcript, child)}
    times = {str(path): path.stat().st_mtime_ns // 1_000_000 + 1_000 for path in (transcript, child)}
    if change == "root":
        sql_contents[str(transcript)] = sql_contents[str(transcript)].replace('"session"', '"Session"')
    elif change == "child":
        sql_contents[str(child)] = sql_contents[str(child)].replace('"child"', '"Child"')
    elif change == "stored-only-child":
        missing = str(child.with_name("other.jsonl"))
        times[missing] = times[str(child)]
        sql_contents[missing] = sql_contents[str(child)]
    elif change == "artifact-rows":
        tree = transcript.with_suffix("")
        for directory in ("LoCaL/nested", "sub/Annotation-Drafts"):
            scratch = tree / directory / "event.jsonl"
            scratch.parent.mkdir(parents=True)
            scratch.touch()
            if directory.startswith("LoCaL"):
                times[str(scratch)] = times[str(child)]
                sql_contents[str(scratch)] = '{"scratch":"old SQL content"}\n'
    elif change == "local-only-empty":
        child.with_name("empty.jsonl").touch()
    elif change in {"prefix", "tree-prefixes", "divergent-prefix"}:
        sql_contents[str(transcript)] += '{"type":"message","content":"SQL-only turn"}\n'
        if change == "tree-prefixes":
            sql_contents[str(child)] += '{"type":"message","content":"SQL-only child turn"}\n'
        elif change == "divergent-prefix":
            sql_contents[str(transcript)] = sql_contents[str(transcript)].replace('"session"', '"Session"')
    elif change == "local-longer":
        _ = transcript.write_text(transcript.read_text() + '{"type":"message","content":"local-only turn"}\n')
    local = {path: path.read_bytes() for path in (transcript, child)}
    original = json.dumps(times)
    _ = rows.write_text(original)
    target = {"id": SID, "prefix": SID[:8], "path": str(transcript)}[selector]
    got = run("--resume", target, ROW_CONTENTS=json.dumps(sql_contents),
              ROW_LENGTHS=json.dumps({path: len(body.encode()) for path, body in sql_contents.items()}))
    if change in {"identical", "prefix", "tree-prefixes", "stored-only-child", "artifact-rows"}:
        assert got.returncode == 0, got.stderr
    else:
        assert got.returncode == 3 and str(transcript) in got.stderr
        assert "stored copy is older" in got.stderr and got.stdout == ""
        if change == "divergent-prefix":
            assert "content differs" in got.stderr
        elif change == "local-longer":
            assert "larger than" in got.stderr
        elif change == "local-only-empty":
            assert "missing from the stored session tree" in got.stderr
        assert run("--continue").returncode == 0
    assert rows.read_text() == original
    assert {path: path.read_bytes() for path in local} == local
    assert not rows.with_name("spool-events").exists()


@pytest.mark.parametrize(("case", "refusal"), [
    ("rewrite", ""),
    ("shorter-sql", ""),
    ("edited-local", "content differs"),
    ("grown-local", "larger than"),
    ("unverified-sql", "noncontiguous"),
    ("edited-but-prefix", ""),
    ("escaped-nul", ""),
])
def test_named_resume_after_adopted_sql_rewrite(launch: Fixture, case: str, refusal: str) -> None:
    run, dsn, transcript, child, rows, _ = launch
    _ = child.write_text(child.read_text() + '{"type":"toolResult","output":"old result"}\n')
    if case == "escaped-nul":
        _ = child.write_text(child.read_text().replace("old result", "old\0result"))
    adopted = run("--resume", SID, AGENT_SESSION_PREPARE_ONLY="1")
    assert adopted.returncode == 0, adopted.stderr
    assert not rows.with_suffix(".json.argv").exists()
    sql = {str(transcript): transcript.read_text(), str(child): child.read_text().replace("old result", "new result")}
    if case in {"rewrite", "shorter-sql"}:
        sql[str(transcript)] = sql[str(transcript)].replace('{"type":"session",', '{"type":"session","captured":true,')
    if case in {"shorter-sql", "grown-local"}:
        sql[str(child)] = '{"type":"session","id":"child"}\n'
    elif case == "escaped-nul":
        sql[str(child)] = sql[str(child)].replace("old\0result", "redacted")
    if case == "edited-local":
        before = child.stat()
        _ = child.write_text(child.read_text().replace("old result", "my own log"))
        os.utime(child, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert child.stat().st_size == before.st_size
    elif case == "grown-local":
        _ = child.write_text(child.read_text() + '{"type":"message","content":"local-only"}\n')
    elif case == "edited-but-prefix":
        _ = child.write_text('{"type":"session","id":"child"}\n')
    before_rows = rows.read_bytes()
    before_local = {path: path.read_bytes() for path in (transcript, child)}
    got = run("--resume", SID, ROW_CONTENTS=json.dumps(sql),
              ROW_LENGTHS=json.dumps({path: len(body.encode()) for path, body in sql.items()}),
              UNVERIFIED_PATH=str(child) if case == "unverified-sql" else "")
    if refusal:
        assert got.returncode == 3 and refusal in got.stderr and str(child) in got.stderr, got.stderr
        assert not rows.with_suffix(".json.argv").exists()
    else:
        assert got.returncode == 0 and got.stdout.splitlines() == ["sql", str(dsn), "0", "1"], got.stderr
        assert rows.with_suffix(".json.argv").read_bytes() == b"--resume\0" + SID.encode() + b"\0"
    assert rows.read_bytes() == before_rows
    assert {path: path.read_bytes() for path in before_local} == before_local


@pytest.mark.parametrize("case", ["matches-audit", "edited-after-audit", "no-sql-child", "local-only-id", "wrong-header"])
def test_legacy_divergence_requires_matching_audit(launch: Fixture, case: str, tmp_path: Path) -> None:
    run, _, transcript, child, rows, _ = launch
    _ = child.write_text(child.read_text() + '{"type":"message","id":"kept","content":"old"}\n')
    sql = {str(transcript): transcript.read_text().replace('"session",', '"session","captured":true,'),
           str(child): child.read_text().replace('"old"', '"rewritten"')}
    if case == "local-only-id":
        _ = child.write_text(child.read_text() + '{"type":"message","id":"unstored","content":"local-only"}\n')
    elif case == "wrong-header":
        sql[str(child)] = sql[str(child)].replace('"child"', '"different-session"')
    recorded = {str(transcript): 1, str(child): 1} if case != "no-sql-child" else {str(transcript): 1}
    _ = rows.write_text(json.dumps(recorded))
    audit = tmp_path / "audit.json"
    _ = audit.write_text(json.dumps({str(p.relative_to(transcript.parent)): hashlib.sha256(p.read_bytes()).hexdigest()
                                    for p in (transcript, child)}))
    if case == "edited-after-audit":
        _ = child.write_text(child.read_text().replace('"child"', '"Child"'))
    env = {"ROW_CONTENTS": json.dumps(sql),
           "ROW_LENGTHS": json.dumps({path: len(body.encode()) for path, body in sql.items()})}
    before = run("--resume", SID, **env)
    assert before.returncode == 3 and not rows.with_suffix(".json.argv").exists(), before.stderr
    admitted = run("record-audited", str(transcript), "--audited-digests", str(audit), **env)
    after = run("--resume", SID, **env)
    if case == "matches-audit":
        assert admitted.returncode == 0 and after.returncode == 0, admitted.stderr + after.stderr
        _ = child.write_text(child.read_text() + '{"type":"message","id":"new-local-only"}\n')
        _ = audit.write_text(json.dumps({str(p.relative_to(transcript.parent)): hashlib.sha256(p.read_bytes()).hexdigest()
                                        for p in (transcript, child)}))
        rejected = run("record-audited", str(transcript), "--audited-digests", str(audit), **env)
        assert rejected.returncode == 3 and "local-only entry ID 'new-local-only'" in rejected.stderr, rejected.stderr
        still_refused = run("--resume", SID, **env)
        assert still_refused.returncode == 3 and "larger than" in still_refused.stderr, still_refused.stderr
    else:
        reason = {"edited-after-audit": "does not match the audited digest",
                  "local-only-id": "unstored", "wrong-header": "header session ID",
                  "no-sql-child": "missing from the stored session tree"}[case]
        assert admitted.returncode == 3 and reason in admitted.stderr, admitted.stderr
        assert after.returncode == 3 and not rows.with_suffix(".json.argv").exists(), after.stderr
    assert json.loads(rows.read_text()) == recorded


def test_stored_backfills_a_legacy_prefix_then_accepts_sql_rewrites(launch: Fixture) -> None:
    run, _, transcript, child, rows, _ = launch
    _ = rows.write_text(json.dumps({str(path): 1 for path in (transcript, child)}))
    checked = run("stored", str(transcript))
    assert checked.returncode == 0, checked.stderr
    assert list((transcript.parents[3] / "session-adoptions-v1").glob("*.json"))
    sql = {str(transcript): transcript.read_text().replace('"session",', '"session","captured":true,'),
           str(child): child.read_text()}
    rewrote = run("stored", str(transcript), ROW_CONTENTS=json.dumps(sql),
                  ROW_LENGTHS=json.dumps({path: len(body.encode()) for path, body in sql.items()}))
    assert rewrote.returncode == 0, rewrote.stderr
    original_child = child.read_text()
    sql[str(child)] = original_child.replace('"child"', '"Child"')
    _ = child.write_text(sql[str(child)])
    other = child.with_name("other.jsonl")
    _ = other.write_text('{"type":"session","id":"another-child"}\n')
    sql[str(other)] = other.read_text()
    _ = rows.write_text(json.dumps({path: 1 for path in sql}))
    lengths = json.dumps({path: len(body.encode()) for path, body in sql.items()})
    merged = run("stored", str(transcript), ROW_CONTENTS=json.dumps(sql), ROW_LENGTHS=lengths)
    assert merged.returncode == 0, merged.stderr
    _ = child.write_text(original_child)
    sql[str(other)] = sql[str(other)].replace('"session"', '"Session"')
    both_recorded = run("stored", str(transcript), ROW_CONTENTS=json.dumps(sql), ROW_LENGTHS=lengths)
    assert both_recorded.returncode == 0, both_recorded.stderr


@pytest.mark.parametrize("recover", ["prefix", "audit"])
def test_stored_accepts_reconciled_bytes_and_keeps_the_imported_digest(
    launch: Fixture, recover: str, tmp_path: Path,
) -> None:
    run, _, transcript, child, rows, _ = launch
    original = transcript.read_text() + '{"type":"message","id":"kept","content":"original"}\n'
    _ = transcript.write_text(original)
    imported = run("check-tree", str(transcript))
    assert imported.returncode == 0, imported.stderr
    reconciled = original.replace('"original"', '"SQL first rewrite"')
    latest = original.replace('"original"', '"SQL second rewrite"')

    def store_args(body: str) -> dict[str, str]:
        sql = {str(transcript): body, str(child): child.read_text()}
        return {"ROW_CONTENTS": json.dumps(sql),
                "ROW_LENGTHS": json.dumps({path: len(text.encode()) for path, text in sql.items()})}

    first = run("stored", str(transcript), **store_args(reconciled))
    assert first.returncode == 0, first.stderr
    _ = transcript.write_text(original + '{"type":"message","id":"local-only"}\n')
    refused = run("stored", str(transcript), **store_args(reconciled))
    assert refused.returncode == 3, refused.stderr

    _ = transcript.write_text(reconciled)
    if recover == "prefix":
        recovered = run("stored", str(transcript), **store_args(reconciled))
    else:
        audit = tmp_path / "audit.json"
        _ = audit.write_text(json.dumps({str(p.relative_to(transcript.parent)): hashlib.sha256(p.read_bytes()).hexdigest()
                                        for p in (transcript, child)}))
        recovered = run("record-audited", str(transcript), "--audited-digests", str(audit), **store_args(latest))
    assert recovered.returncode == 0, recovered.stderr
    for content in (reconciled, original):
        _ = transcript.write_text(content)
        checked = run("stored", str(transcript), **store_args(latest))
        assert checked.returncode == 0, checked.stderr
    assert set(cast(dict[str, int], json.loads(rows.read_text()))) == {str(transcript), str(child)}


@pytest.mark.parametrize("obstacle", ["non-private", "contended"])
def test_stored_skips_unavailable_backfill(launch: Fixture, obstacle: str) -> None:
    run, _, transcript, child, rows, _ = launch
    _ = rows.write_text(json.dumps({str(path): 1 for path in (transcript, child)}))
    directory = transcript.parents[3] / "session-adoptions-v1"
    directory.mkdir(mode=0o700)
    if obstacle == "non-private":
        directory.chmod(0o755)
        reason = "not a private adoption-record directory"
        result = run("stored", str(transcript))
    else:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            reason = "timed out locking"
            result = run("stored", str(transcript), FIXTURE_TIMEOUT="30")
        finally:
            os.close(fd)
    assert result.returncode == 0 and "skipped adoption backfill" in result.stderr and reason in result.stderr, result.stderr
    assert not any(directory.iterdir())


def test_stored_names_an_ignored_adoption_record(launch: Fixture) -> None:
    run, _, transcript, child, _, _ = launch
    imported = run("check-tree", str(transcript))
    assert imported.returncode == 0, imported.stderr
    record, = (transcript.parents[3] / "session-adoptions-v1").glob("*.json")
    record.chmod(0o644)
    sql = {str(transcript): transcript.read_text().replace('"session"', '"Session"'),
           str(child): child.read_text()}
    refused = run("stored", str(transcript), ROW_CONTENTS=json.dumps(sql))
    assert refused.returncode == 3 and str(record) in refused.stderr and "ignored" in refused.stderr, refused.stderr


def test_import_reports_commit_when_adoption_record_cannot_be_written(launch: Fixture) -> None:
    run, _, transcript, child, rows, _ = launch
    directory = transcript.parents[3] / "session-adoptions-v1"
    directory.mkdir()
    directory.chmod(0o755)
    imported = run("check-tree", str(transcript))
    assert imported.returncode == 3 and f"imported {transcript} but could not save" in imported.stderr, imported.stderr
    assert set(cast(dict[str, int], json.loads(rows.read_text()))) == {str(transcript), str(child)}


@pytest.mark.parametrize("args", [
    ("--continue", "--model", "anthropic/claude-opus-5-5", SID),
    (f"--continue={SID}",),
    ("-p", "--", SID),
])
def test_full_id_token_checks_its_local_tree(launch: Fixture, args: tuple[str, ...]) -> None:
    run, _, transcript, child, rows, _ = launch
    files = (transcript, child)
    original = json.dumps({str(path): path.stat().st_mtime_ns // 1_000_000 + 1_000 for path in files})
    _ = rows.write_text(original)
    contents = {str(transcript): transcript.read_text().replace('"session"', '"Session"'),
                str(child): child.read_text()}
    got = run(*args, PI_CODING_AGENT_SESSION_DIR="", ROW_CONTENTS=json.dumps(contents))
    assert got.returncode == 3 and "stored copy is older" in got.stderr, got
    assert str(transcript) in got.stderr and got.stdout == ""
    assert rows.read_text() == original and not rows.with_suffix(".json.argv").exists()


@pytest.mark.parametrize("target", [SID, SID[:8]])
def test_named_resume_refuses_every_local_duplicate_even_with_a_sql_row(launch: Fixture, target: str) -> None:
    run, _, transcript, _, rows, _ = launch
    duplicate = transcript.with_name(transcript.name.replace("00-00-00-000Z", "00-00-01-000Z"))
    stored = transcript.read_text()
    newer = stored + '{"type":"message","content":"unimported local turn"}\n'
    _ = transcript.write_text(newer)
    _ = duplicate.write_text(newer)
    original = json.dumps({str(transcript): 1})
    _ = rows.write_text(original)
    got = run("--resume", target, ROW_CONTENTS=json.dumps({str(transcript): stored}),
              ROW_LENGTHS=json.dumps({str(transcript): len(stored.encode())}))
    assert got.returncode == 3 and "ambiguous local" in got.stderr, got
    assert str(transcript) in got.stderr and str(duplicate) in got.stderr and got.stdout == ""
    assert rows.read_text() == original and not rows.with_suffix(".json.argv").exists()


@pytest.mark.parametrize("indexed", [True, False])
def test_existing_sql_row_at_another_path_keeps_same_id_out_of_adoption(launch: Fixture, indexed: bool) -> None:
    run, _, transcript, _, rows, _ = launch
    other = transcript.parent.with_name("-other") / transcript.name
    original = json.dumps({str(other): 1})
    _ = rows.write_text(original)
    got = run("-c", UNINDEXED_ID="" if indexed else SID)
    assert got.returncode == 0, got.stderr
    assert rows.read_text() == original

def test_box_launch_uses_sql_without_importing_local_transcripts(launch: Fixture) -> None:
    run, _, _, _, rows, _ = launch
    got = run("--resume", SID, AGENTBOX_BOX="agentbox-1234")
    assert got.returncode == 0, got.stderr
    assert rows.read_text() == "{}"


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


def test_launch_skips_both_local_copies_of_a_duplicate_id(launch: Fixture) -> None:
    run, _, transcript, _, rows, _ = launch
    duplicate = transcript.with_name(transcript.name.replace("00-00-00-000Z", "00-00-01-000Z"))
    _ = duplicate.write_text(transcript.read_text())
    got = run("--resume", str(transcript), PI_CODING_AGENT_SESSION_DIR=str(transcript.parent))
    assert got.returncode == 0, got.stderr
    assert rows.read_text() == "{}"


@pytest.mark.parametrize("child_exists", [True, False])
def test_existing_parent_cannot_hide_local_child_changes(launch: Fixture, child_exists: bool) -> None:
    run, _, transcript, child, rows, importer = launch
    stored = {str(transcript): transcript.stat().st_mtime_ns // 1_000_000}
    if child_exists:
        stored[str(child)] = child.stat().st_mtime_ns // 1_000_000 - 60_000
    _ = rows.write_text(json.dumps(stored))
    importer.unlink()
    got = run("check-tree", str(transcript), ROW_CONTENTS=json.dumps({str(child): child.read_text().replace('"child"', '"Child"')}))
    assert got.returncode == 3 and str(child) in got.stderr
    assert rows.read_text() == json.dumps(stored) and got.stdout == ""


def test_private_config_prepares_original_session_directory(launch: Fixture) -> None:
    run, _, transcript, _, rows, _ = launch
    work = transcript.parents[4] / "project"
    work.mkdir()
    bucket = transcript.parent.with_name("-project")
    _ = transcript.parent.rename(bucket)
    got = run("-c", "--cwd", str(work), OMP_CONFIG_ROOT=str(work / "private"),
              DOTFILES_OMP_ADOPTION_AGENT_DIR=str(bucket.parents[1]), PI_CODING_AGENT_SESSION_DIR="")
    assert got.returncode == 0, got.stderr
    assert str(bucket / transcript.name) in cast(dict[str, int], json.loads(rows.read_text()))


def test_id_created_under_another_path_after_lookup_is_not_imported(launch: Fixture) -> None:
    run, _, transcript, _, rows, _ = launch
    alias = transcript.parent / "other" / transcript.name
    got = run("--resume", str(transcript), RACE_ROOT=str(transcript), RACE_ALIAS=str(alias), RACE_SID=SID)
    assert got.returncode == 3 and not got.stdout, got.stderr
    contents = cast(dict[str, int], json.loads(rows.read_text()))
    assert str(alias) in contents and str(transcript) not in contents
    assert not rows.with_suffix(".json.argv").exists()


@pytest.mark.parametrize("account", ["", "test@project.iam.gserviceaccount.com"])
def test_opted_in_host_never_uses_files_after_runtime_reset(launch: Fixture, tmp_path: Path, account: str) -> None:
    run, dsn, transcript, _, rows, _ = launch
    dsn.unlink()
    marker = tmp_path / "home/.omp/session-sql-enabled"
    marker.touch()
    got = run("--resume", str(transcript), DSN_ACCOUNT=account)
    if account:
        assert got.returncode == 0, got.stderr
        assert dsn.read_text() == "postgres://test%40project.iam@127.0.0.1:5432/omp_sessions?sslmode=disable\n"
        assert got.stdout.splitlines()[0] == "sql"
    else:
        assert got.returncode != 0
        assert got.stdout == "" and rows.read_text() == "{}"
        assert "systemctl --user start omp-session-dsn.service" in got.stderr


def test_pre_rollout_box_prints_host_command_that_resumes_same_session(launch: Fixture, tmp_path: Path) -> None:
    run, dsn, transcript, _, rows, _ = launch
    route = dsn.read_bytes()
    dsn.unlink()
    home = tmp_path / "home"
    (home / ".omp/session-sql-enabled").touch()
    _ = (dsn.parents[1] / "agentbox-session").write_text(f"version=1\nsession={SID}\nfile={transcript}\n")
    work = tmp_path / "work tree"
    work.mkdir()
    got = run(AGENTBOX_BOX="agentbox-1234", AGENTBOX_DIRS=str(work))
    assert got.returncode == 3 and got.stdout == ""
    assert not dsn.exists() and rows.read_text() == "{}"
    hint = next(line.partition("on the host run ")[2] for line in got.stderr.splitlines()
                if line.startswith("omp-session-dsn:"))
    assert shlex.split(hint) == [
        "agentbox", "new", "--drop-gone-dirs", "--dir", str(work), "--", "omp", "--resume", str(transcript),
    ]
    _ = dsn.write_bytes(route)
    resumed = run("--resume", str(transcript))
    assert resumed.returncode == 0 and resumed.stdout.splitlines()[0] == "sql", resumed.stderr
    assert str(transcript) in cast(dict[str, int], json.loads(rows.read_text()))


@pytest.mark.parametrize("command", ["plugin", "plugins"])
@pytest.mark.parametrize("has_route", [False, True])
def test_plugin_command_does_not_prepare_session_storage(
    launch: Fixture, tmp_path: Path, has_route: bool, command: str,
) -> None:
    run, dsn, _, _, rows, _ = launch
    (tmp_path / "home/.omp/session-sql-enabled").touch()
    if not has_route:
        dsn.unlink()
    got = run(command, "marketplace", "list", AGENTBOX_BOX="agentbox-1234")
    assert got.returncode == 0, got.stderr
    assert got.stdout.splitlines() == ["files", "none", "unset", "unset"]
    assert rows.with_suffix(".json.argv").read_bytes() == command.encode() + b"\0marketplace\0list\0"


def test_old_box_without_report_uses_the_explicit_transcript(launch: Fixture, tmp_path: Path) -> None:
    run, dsn, transcript, _, _, _ = launch
    dsn.unlink()
    (tmp_path / "home/.omp/session-sql-enabled").touch()
    got = run("--resume", str(transcript), AGENTBOX_BOX="agentbox-1234", AGENTBOX_DIRS=str(tmp_path))
    assert got.returncode == 3
    assert shlex.split(got.stderr.partition("on the host run ")[2])[-3:] == ["omp", "--resume", str(transcript)]


@pytest.mark.parametrize("selector", ["sql-only", "archive", "id"])
def test_old_box_recovery_prefers_explicit_selector_over_report(
    launch: Fixture, tmp_path: Path, selector: str,
) -> None:
    run, dsn, transcript, _, _, _ = launch
    dsn.unlink()
    (tmp_path / "home/.omp/session-sql-enabled").touch()
    _ = (dsn.parents[1] / "agentbox-session").write_text(f"version=1\nsession={SID}\nfile={transcript}\n")
    other_id = SID[:-1] + "2"
    if selector == "archive":
        archive = tmp_path / "archive"
        archive.mkdir()
        alias = archive / transcript.name
        alias.symlink_to(transcript)
        (archive / transcript.stem).mkdir()
        target = str(alias)
    elif selector == "sql-only":
        target = str(transcript.with_name(transcript.name.replace(SID, other_id)))
        assert not Path(target).exists()
    else:
        target = SID[:8]
    got = run("--resume", target, AGENTBOX_BOX="agentbox-1234", AGENTBOX_DIRS=str(tmp_path))
    assert got.returncode == 3
    assert shlex.split(got.stderr.partition("on the host run ")[2])[-3:] == ["omp", "--resume", target]


def test_old_box_without_any_session_prints_a_marked_transcript_field(launch: Fixture, tmp_path: Path) -> None:
    run, dsn, _, _, _, _ = launch
    dsn.unlink()
    (tmp_path / "home/.omp/session-sql-enabled").touch()
    got = run(AGENTBOX_BOX="agentbox-1234", AGENTBOX_DIRS=str(tmp_path))
    assert got.returncode == 3
    assert "transcript is unknown" in got.stderr
    assert shlex.split(got.stderr.partition("on the host run ")[2])[-3:] == ["omp", "--resume", "<transcript>"]


@pytest.mark.parametrize(("launcher", "storage", "stray_dsn", "file_storage"), [
    ("runner", "", False, True), ("runner", "", True, True),
    ("another process", "", False, False), ("runner", "sql", False, False),
])
def test_box_without_route_keeps_its_runner_launch_on_file_storage(
    launch: Fixture, tmp_path: Path, launcher: str, storage: str, stray_dsn: bool, file_storage: bool,
) -> None:
    """A box made without the route runs its session on file storage, and its runner
    (scripts/agentbox-run.ts, here this test process) relaunches it there on a restart. The
    launcher refused that relaunch after the hang-up and ended four box sessions (2026-12-22 and
    2026-12-24). A DSN file in the box's own runtime directory gives it no route: one written in
    agentbox-ffcfd86bfcac sent its relaunch to SQL, which it could not reach, and ended it
    (2026-12-24 11:24Z). Any other omp in the box, and a box whose session is on SQL, are still
    refused with the host command."""
    run, dsn, transcript, _, rows, _ = launch
    if not stray_dsn:
        dsn.unlink()
    (tmp_path / "home/.omp/session-sql-enabled").touch()
    got = run("--resume", str(transcript), AGENTBOX_BOX="agentbox-1234", AGENTBOX_DIRS=str(tmp_path),
              AGENTBOX_RUNNER_PID=str(os.getpid() if launcher == "runner" else 1),
              **({"OMP_SESSION_STORAGE": storage} if storage else {}))
    if file_storage:
        assert got.returncode == 0, got.stderr
        assert got.stdout.splitlines() == ["file", "none", "unset", "1"]
        assert rows.with_suffix(".json.argv").read_bytes() == f"--resume\0{transcript}\0".encode()
    else:
        assert got.returncode == 3 and "has no SQL route" in got.stderr, got.stderr
        assert not rows.with_suffix(".json.argv").exists()
    assert dsn.exists() == stray_dsn and rows.read_text() == "{}"


def test_dsn_writer_writes_no_dsn_in_a_box(launch: Fixture, tmp_path: Path) -> None:
    """A box's DSN is the host's, bound read-only with the route; a box without the route has
    none. A run of this script inside agentbox-ffcfd86bfcac (2026-12-22 21:25) wrote one into the
    box's runtime directory anyway, and that file later sent the box's relaunch to SQL."""
    _, dsn, _, _, _, _ = launch
    dsn.unlink()
    env = {"PATH": f"{tmp_path}/bin:/usr/bin:/bin", "HOME": str(tmp_path / "home"),
           "XDG_RUNTIME_DIR": str(dsn.parents[1]), "DSN_ACCOUNT": "test@project.iam.gserviceaccount.com"}
    writer = [str(DOTFILES / "scripts/omp-session-dsn")]
    boxed = subprocess.run(writer, env=env | {"AGENTBOX_BOX": "agentbox-1234"},
                           capture_output=True, text=True, timeout=30, check=False)
    assert boxed.returncode == 1 and "nothing was written" in boxed.stderr, boxed.stderr
    assert not dsn.exists()
    host = subprocess.run(writer, env=env, capture_output=True, text=True, timeout=30, check=False)
    assert host.returncode == 0, host.stderr
    assert dsn.read_text() == "postgres://test%40project.iam@127.0.0.1:5432/omp_sessions?sslmode=disable\n"


@pytest.mark.parametrize("held", [False, True])
def test_file_storage_knob_keeps_one_host_launch_on_file_storage(launch: Fixture, tmp_path: Path, held: bool) -> None:
    """OMP_SESSION_FILE_STORAGE=1 resumes a file-storage session on file storage on a host with the
    route (the host's restart loop of INFRA-9191 ran a copy of this script with its SQL tests set
    false). It is unset for omp, the SQL settings a caller passed are dropped, nothing is adopted,
    and the live-writer guard still applies. The same launch without it uses SQL."""
    run, dsn, transcript, _, rows, _ = launch
    executable(tmp_path / "bin/omp", '#!/bin/bash\nprintf "%s\\n" "${OMP_SESSION_STORAGE:-files}" '
               '"${OMP_SESSION_SQL_DSN_FILE:-none}" "${OMP_SESSION_FILE_STORAGE-unset}"\n')
    knob = {"OMP_SESSION_FILE_STORAGE": "1", "OMP_SESSION_STORAGE": "sql", "OMP_SESSION_SQL_DSN_FILE": str(dsn)}
    got = run("--resume", str(transcript), **knob, **({"HELD": "1"} if held else {}))
    if held:
        assert got.returncode == 3 and "running already" in got.stderr, got.stderr
    else:
        assert got.returncode == 0, got.stderr
        assert got.stdout.splitlines() == ["file", "none", "unset"]
    assert dsn.exists() and rows.read_text() == "{}"
    control = run("--resume", str(transcript))
    assert control.returncode == 0 and control.stdout.splitlines()[0] == "sql", control.stderr
    assert str(transcript) in cast(dict[str, int], json.loads(rows.read_text()))


def test_host_sql_resume_rejects_live_owner_even_for_known_row(launch: Fixture) -> None:
    run, _, transcript, child, rows, _ = launch
    _ = rows.write_text(json.dumps({str(p): 1 for p in (transcript, child)}))
    got = run("--resume", SID, HELD="1")
    assert got.returncode == 3 and "running already" in got.stderr
    assert not rows.with_suffix(".json.argv").exists()


@pytest.mark.parametrize("legacy", [False, True])
def test_old_repo_box_recovery_names_clone_before_the_host_command(launch: Fixture, tmp_path: Path, legacy: bool) -> None:
    _, dsn, transcript, _, _, _ = launch
    dsn.unlink()
    home = tmp_path / "home"
    (home / ".omp/session-sql-enabled").touch()
    _ = (dsn.parents[1] / "agentbox-session").write_text(f"version=1\nsession={SID}\nfile={transcript}\n")
    root = tmp_path / "custom containers"
    clone = root / "agentbox-1234/legion"
    clone.mkdir(parents=True)
    box_env = {"AGENTBOX_WORKSPACE": str(clone.parent)} if legacy else {"AGENTBOX_BOXES": str(root)}
    got = subprocess.run([str(DOTFILES / "scripts/omp-session-dsn"), "--ensure", str(dsn)], cwd=clone,
                         env={"PATH": "/usr/bin:/bin", "HOME": str(home), "AGENTBOX_BOX": "agentbox-1234",
                              "XDG_RUNTIME_DIR": str(dsn.parents[1]), **box_env},
                         capture_output=True, text=True, timeout=12, check=False)
    assert got.returncode == 3, got.stderr
    notice, command = got.stderr.split("on the host run ")
    assert shlex.split(notice.partition("Save or push the clone at ")[2])[0] == str(clone)
    assert "before the old box exits." in notice
    assert shlex.split(command) == [
        "agentbox", "new", "--drop-gone-dirs", "legion", "--", "omp", "--resume", str(transcript), "--resume-in-cwd",
    ]
