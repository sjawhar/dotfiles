"""PostgreSQL controls for session adoption and resume.

Use the pinned omp binary and a disposable PostgreSQL server on loopback port 5432:

    OMP_TEST_BINARY="$(mise which omp)" OMP_TEST_DSN_FILE="$fixture_dsn_file" \
      OMP_TEST_IMPORTER="$fixture_importer" PYTHONPATH=. \
      uvx pytest@9.2.0 scripts/tests/test_agent_session_sql_limits.py

Do not point this suite at a runtime session database. The scripts-tests workflow
uses a disposable PostgreSQL database and runs the stored-prefix cases without
the private importer.
"""

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple, cast
from uuid import UUID, uuid4

import pytest

DOTFILES = Path(__file__).resolve().parents[2]
BINARY = os.environ.get("OMP_TEST_BINARY")
DSN_FILE = os.environ.get("OMP_TEST_DSN_FILE")
IMPORTER = os.environ.get("OMP_TEST_IMPORTER")
pytestmark = pytest.mark.skipif(not (BINARY and DSN_FILE), reason="pinned omp and SQL route required")
requires_importer = pytest.mark.skipif(not IMPORTER, reason="private session importer required")


async def rpc_snapshot(command: list[str], cwd: Path, env: dict[str, str]) -> tuple[str, list[object]]:
    proc = await asyncio.create_subprocess_exec(*command, cwd=cwd, env=env, stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    stderr = asyncio.create_task(proc.stderr.read())
    answers: dict[str, dict[str, object]] = {}
    try:
        for key in ("get_state", "get_messages"):
            proc.stdin.write((json.dumps({"id": key, "type": key}) + "\n").encode())
        await proc.stdin.drain()
        async with asyncio.timeout(55):
            while len(answers) != 2:
                line = await proc.stdout.readline()
                if not line:
                    raise AssertionError((await stderr).decode())
                event = cast(dict[str, object], json.loads(line))
                key = event.get("id")
                if isinstance(key, str) and key in {"get_state", "get_messages"}:
                    assert event.get("success"), event
                    answers[key] = cast(dict[str, object], event["data"])
    finally:
        proc.stdin.close()
        try:
            async with asyncio.timeout(45):
                # Drain late RPC events so the child can exit even if its pipe fills.
                _ = await proc.stdout.read()
                status = await proc.wait()
        except TimeoutError:
            proc.kill()
            _ = await proc.stdout.read()
            _ = await proc.wait()
            raise
    assert status == 0, (await stderr).decode()
    return cast(str, answers["get_state"]["sessionId"]), cast(list[object], answers["get_messages"]["messages"])


def stored_rows(dsn: Path, transcript: Path) -> int:
    result = subprocess.check_output(
        ["psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-v", f"transcript={transcript}",
         "-d", dsn.read_text().strip(), "-f", "-"],
        input="BEGIN READ ONLY;\nSELECT count(*) FROM public.omp_session_files WHERE path = :'transcript';\nCOMMIT;\n",
        text=True, timeout=15,
    )
    return int(result)


class Runtime(NamedTuple):
    launch: list[str]
    work: Path
    env: dict[str, str]
    dsn: Path
    transcript: Path
    sid: str
    turn: str


@pytest.fixture
def runtime(tmp_path: Path) -> Runtime:
    assert BINARY and DSN_FILE
    binary = Path(BINARY).resolve()
    home = tmp_path / "home"
    agent = home / ".omp/agent"
    session_dir = agent / "sessions/-work"
    session_dir.mkdir(parents=True)
    work = home / "work"
    work.mkdir()
    runtime = tmp_path / "runtime"
    dsn = runtime / "omp-session-sql/dsn"
    dsn.parent.mkdir(parents=True)
    _ = shutil.copyfile(DSN_FILE, dsn)
    if IMPORTER:
        importer = home / ".local/libexec/omp-session-sql/sweep"
        importer.parent.mkdir(parents=True)
        _ = shutil.copyfile(IMPORTER, importer)
    _ = (agent / "models.yml").write_text("""providers:
  fixture:
    api: openai-completions
    baseUrl: http://127.0.0.1:1/v1
    auth: none
    models:
      - id: fixture
        name: Offline fixture; no model requests
  anthropic:
    api: openai-completions
    baseUrl: http://127.0.0.1:1/v1
    auth: none
    models:
      - id: claude-opus-5-5
        name: Offline Opus fixture; no model requests
""")
    dot = tmp_path / "dotfiles"
    (dot / "scripts").mkdir(parents=True)
    for name in ("agent-spend-env.sh", "omp-session-adopt.py"):
        (dot / "scripts" / name).symlink_to(DOTFILES / "scripts" / name)
    for name, body in {
        "agent-secrets-session": 'exec "$@"',
        "gh-agent-config": "echo /nonexistent",
        # The census boundary is injected; a separate test exercises real host and box writers.
        "omp-session-live": '[[ "${1:-}" == --list ]] || exit 1; cat >/dev/null\n'
                            + 'if [[ -n ${LIVE_ID:-} ]]; then printf "%s\\n" "$LIVE_ID"; fi',
    }.items():
        script = dot / "scripts" / name
        _ = script.write_text("#!/bin/bash\n" + body + "\n")
        script.chmod(0o755)
    sid = str(uuid4())
    turn = f"legacy user turn for cutover control {sid}"
    now = datetime.now(timezone.utc)
    timestamp = now.isoformat()
    transcript = session_dir / f"{now.strftime('%Y-%m-%dT%H-%M-%S')}-000Z_{sid}.jsonl"
    records = [
        {"type": "session", "version": 3, "id": sid, "timestamp": timestamp, "cwd": str(work)},
        {"type": "message", "id": "2468abcd", "parentId": None, "timestamp": timestamp,
         "message": {"role": "user", "content": [{"type": "text", "text": turn}],
                     "timestamp": int(now.timestamp() * 1_000)}},
    ]
    original = "".join(json.dumps(record) + "\n" for record in records).encode()
    _ = transcript.write_bytes(original)
    env = {"HOME": str(home), "PATH": f"{binary.parent}:/usr/bin:/bin", "DOTFILES_DIR": str(dot),
           "XDG_RUNTIME_DIR": str(runtime), "AGENT_SESSION_NVME_HOME": str(tmp_path / "nvme")}
    if bus := os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        env["DBUS_SESSION_BUS_ADDRESS"] = bus
    launch = [str(DOTFILES / "scripts/agent-session"), "omp", "--mode", "rpc", "--no-ui",
              "--no-extensions", "--no-rules", "--no-context-files", "--no-skills", "--no-tools", "--no-lsp"]
    return Runtime(launch, work, env, dsn, transcript, sid, turn)


@requires_importer
@pytest.mark.parametrize("case", ["live-continue", "live-autoResume", "old-continue"])
def test_implicit_resume_leaves_skipped_transcript_recoverable(runtime: Runtime, case: str) -> None:
    launch, work, env, dsn, transcript, sid, turn = runtime
    launch = [*launch, "--model", "fixture/fixture"]
    original = transcript.read_bytes()
    if case == "old-continue":
        past = transcript.stat().st_mtime_ns - 30 * 86_400 * 1_000_000_000
        os.utime(transcript, ns=(past, past))
    before = transcript.stat().st_mtime_ns
    if case == "live-autoResume":
        _ = (transcript.parents[2] / "config.yml").write_text("autoResume: true\n")
    implicit = [] if case == "live-autoResume" else ["--continue"]
    live = {"LIVE_ID": sid} if case.startswith("live-") else {}
    new_id, empty_history = asyncio.run(rpc_snapshot(launch + implicit, work, env | live))
    assert UUID(new_id) != UUID(sid) and not empty_history
    assert transcript.read_bytes() == original and transcript.stat().st_mtime_ns == before
    assert stored_rows(dsn, transcript) == 0
    resumed, history = asyncio.run(rpc_snapshot(launch + ["--resume", sid], work, env))
    assert resumed == sid and turn in json.dumps(history)
    assert transcript.read_bytes() == original
    assert stored_rows(dsn, transcript) == 1


@requires_importer
@pytest.mark.parametrize("case", ["separated-id", "duplicate-id"])
def test_named_resume_never_opens_an_older_sql_copy(runtime: Runtime, case: str) -> None:
    launch, work, env, dsn, transcript, sid, turn = runtime
    explicit_resume = launch + ["--model", "fixture/fixture", "--resume", sid]
    # Seed PostgreSQL through the real adopter. A byte-identical named resume
    # is the positive control for both the launcher and the pinned runtime.
    assert asyncio.run(rpc_snapshot(explicit_resume, work, env))[0] == sid
    stored_id, history = asyncio.run(rpc_snapshot(explicit_resume, work, env))
    assert stored_id == sid and turn in json.dumps(history)
    assert stored_rows(dsn, transcript) == 1

    now = datetime.now(timezone.utc)
    omitted = {"type": "message", "id": "1357abcd", "parentId": "2468abcd", "timestamp": now.isoformat(),
               "message": {"role": "user", "content": [{"type": "text", "text": "local-only turn"}],
                           "timestamp": int(now.timestamp() * 1_000)}}
    newer = transcript.read_bytes() + (json.dumps(omitted) + "\n").encode()
    _ = transcript.write_bytes(newer)
    duplicate = None
    if case == "separated-id":
        command = launch + ["--continue", "--model", "anthropic/claude-opus-5-5", sid]
        message = "stored copy is older"
    else:
        duplicate = transcript.with_name("copy_" + transcript.name)
        _ = duplicate.write_bytes(newer)
        command = explicit_resume
        message = "ambiguous local"

    proc = subprocess.run(command, cwd=work, env=env, capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=65, check=False)
    assert proc.returncode == 3 and message in proc.stderr, (proc.returncode, proc.stdout, proc.stderr)
    assert str(transcript) in proc.stderr and not proc.stdout
    if duplicate is not None:
        assert str(duplicate) in proc.stderr and duplicate.read_bytes() == newer
    assert transcript.read_bytes() == newer and stored_rows(dsn, transcript) == 1


@requires_importer
@pytest.mark.parametrize("case", ["prefix", "divergent-prefix", "longer", "identical", "root-and-child-prefixes"])
def test_resume_compares_local_bytes_with_sql_prefix(runtime: Runtime, case: str) -> None:
    launch, work, env, dsn, transcript, sid, turn = runtime
    command = launch + ["--model", "fixture/fixture", "--resume", sid]
    child = transcript.with_suffix("") / "child.jsonl"
    original = transcript.read_bytes()
    now = datetime.now(timezone.utc)
    sql_turn = "SQL-only turn with UTF-8 é"
    extra = (json.dumps({
        "type": "message", "id": "1357abcd", "parentId": "2468abcd", "timestamp": now.isoformat(),
        "message": {"role": "user", "content": [{"type": "text", "text": sql_turn}],
                    "timestamp": int(now.timestamp() * 1_000)},
    }, ensure_ascii=False) + "\n").encode()
    if case in {"prefix", "divergent-prefix", "root-and-child-prefixes"}:
        _ = transcript.write_bytes(original + extra)
    child_prefix = '{"type":"message","content":"é"}\n'.encode()
    if case == "root-and-child-prefixes":
        child.parent.mkdir()
        _ = child.write_bytes(child_prefix + b'{"type":"message"}\n')
    # Adopt the full SQL history, then set the local files to the state at resume.
    adopter = ["/usr/bin/python3", str(Path(env["DOTFILES_DIR"]) / "scripts/omp-session-adopt.py")]
    adopt_env = env | {"OMP_SESSION_SQL_DSN_FILE": str(dsn), "OMP_SESSION_IMPORT_SCOPE": "1"}
    seeded = subprocess.run(adopter + ["adopt", str(transcript)], cwd=work, env=adopt_env,
                            capture_output=True, text=True, timeout=30, check=False)
    assert seeded.returncode == 0, seeded.stderr
    if case == "divergent-prefix":
        _ = transcript.write_bytes(original.replace(b"legacy", b"Legacy"))
    elif case == "longer":
        _ = transcript.write_bytes(original + extra)
    else:
        _ = transcript.write_bytes(original)
    if child.exists():
        _ = child.write_bytes(child_prefix)
    paths = [transcript, child] if child.exists() else [transcript]
    local = [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths]

    def sql_versions() -> str:
        return subprocess.check_output(
            ["psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-v", f"root={transcript}", "-v", f"child={child}",
             "-d", dsn.read_text().strip(), "-f", "-"],
            input="""BEGIN READ ONLY;
SELECT path, xmin, byte_len FROM public.omp_session_files WHERE path IN (:'root', :'child') ORDER BY path;
SELECT path, xmin, start_offset FROM public.omp_session_files_parts
WHERE path IN (:'root', :'child') ORDER BY path, start_offset;
SELECT path, xmin, session_id FROM public.omp_session_files_ids WHERE path IN (:'root', :'child') ORDER BY path;
COMMIT;
""", text=True, timeout=15,
        )

    before = sql_versions()
    assert len(before.splitlines()) == 2 * len(paths) + 1
    checked = subprocess.run(adopter + ["adopt", str(transcript)], cwd=work, env=adopt_env,
                             capture_output=True, text=True, timeout=30, check=False)
    if case in {"divergent-prefix", "longer"}:
        expected = "content differs" if case == "divergent-prefix" else "larger than"
        assert checked.returncode == 3 and expected in checked.stderr, checked.stderr
        refused = subprocess.run(command, cwd=work, env=env, capture_output=True, text=True,
                                 stdin=subprocess.DEVNULL, timeout=65, check=False)
        assert refused.returncode == 3 and expected in refused.stderr and not refused.stdout, refused
    else:
        assert checked.returncode == 0, checked.stderr
        resumed, history = asyncio.run(rpc_snapshot(command, work, env))
        assert resumed == sid and turn in json.dumps(history)
        assert (sql_turn in json.dumps(history, ensure_ascii=False)) == (case != "identical")
    assert [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths] == local
    assert sql_versions() == before


@pytest.mark.parametrize(("offsets", "local", "status", "reason"), [
    ((2, 5), b"AABOX", 0, ""),
    ((2, 5), b"AABOY", 3, "content differs"),
    ((3, 4), b"AABOY", 3, "noncontiguous SQL transcript parts"),
    ((3, 4), b"AABOX", 3, "noncontiguous SQL transcript parts"),
])
def test_stored_prefix_refuses_noncontiguous_parts(
    runtime: Runtime, offsets: tuple[int, int], local: bytes, status: int, reason: str,
) -> None:
    _, work, env, dsn, transcript, _, _ = runtime
    _ = transcript.write_bytes(local)
    _ = subprocess.run(
        ["psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-v", f"path={transcript}",
         "-v", f"first={offsets[0]}", "-v", f"second={offsets[1]}", "-d", dsn.read_text().strip(), "-f", "-"],
        input="""BEGIN;
INSERT INTO public.omp_session_files (path, content, mtime_ms, byte_len) VALUES (:'path', 'AA', 0, 6);
INSERT INTO public.omp_session_files_parts (path, start_offset, content)
VALUES (:'path', :first, 'BOX'), (:'path', :second, 'Y');
COMMIT;
""", text=True, timeout=15, check=True,
    )
    result = subprocess.run(
        ["/usr/bin/python3", str(DOTFILES / "scripts/omp-session-adopt.py"), "stored", str(transcript)],
        cwd=work, env=env | {"OMP_SESSION_SQL_DSN_FILE": str(dsn)},
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == status, result.stderr
    if reason:
        assert reason in result.stderr and str(transcript) in result.stderr, result.stderr


def test_stored_prefix_accepts_a_row_its_session_appended_to_between_the_reads(
    runtime: Runtime, tmp_path: Path,
) -> None:
    """A live session writes to SQL while its own tree is checked.

    The check reads byte_len, then reads the parts. A transcript whose session appends between the
    two is sound: the local file is still a prefix of the stored one. Reporting that as
    noncontiguous parts sent INFRA-9191's move lane to reconcile transcripts that were never broken.
    """
    _, work, env, dsn, transcript, _, _ = runtime
    url = dsn.read_text().strip()
    _ = transcript.write_bytes(b"AABOX")

    _ = subprocess.run(
        ["psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-v", f"path={transcript}", "-d", url, "-f", "-"],
        input="""BEGIN;
INSERT INTO public.omp_session_files (path, content, mtime_ms, byte_len) VALUES (:'path', 'AA', 0, 5);
INSERT INTO public.omp_session_files_parts (path, start_offset, content) VALUES (:'path', 2, 'BOX');
COMMIT;
""", text=True, timeout=15, check=True,
    )
    # Append once, after the byte_len read and before the parts read, by the session's own route.
    appended = tmp_path / "appended"
    shim = tmp_path / "psql-shim"
    shim.mkdir()
    real = shutil.which("psql", path=env["PATH"])
    assert real, env["PATH"]
    grow = ("BEGIN;\\n"
            "INSERT INTO public.omp_session_files_parts (path, start_offset, content)"
            " VALUES (:'path', 5, 'YZ');\\n"
            "UPDATE public.omp_session_files SET byte_len = 7 WHERE path = :'path';\\nCOMMIT;\\n")
    script = shim / "psql"
    _ = script.write_text(f'''#!/usr/bin/python3
import subprocess, sys
from pathlib import Path
sent = sys.stdin.read() if "-" in sys.argv else None
appended = Path({str(appended)!r})
if "sha256(" in (sent or "") and not appended.exists():
    subprocess.run([{real!r}, "-XqAt", "-v", "ON_ERROR_STOP=1", "-v", {f"path={transcript}"!r},
                    "-d", {url!r}, "-f", "-"], input="{grow}", text=True, check=True, timeout=15)
    _ = appended.write_text("1")
sys.exit(subprocess.run([{real!r}] + sys.argv[1:], input=sent, text=True).returncode)
''')
    script.chmod(0o755)

    result = subprocess.run(
        ["/usr/bin/python3", str(DOTFILES / "scripts/omp-session-adopt.py"), "stored", str(transcript)],
        cwd=work, env=env | {"OMP_SESSION_SQL_DSN_FILE": str(dsn), "PATH": f"{shim}:{env['PATH']}"},
        capture_output=True, text=True, timeout=30, check=False,
    )
    # Control: without this the check would pass on a row that never moved, proving nothing.
    assert appended.is_file(), f"the parts read never ran, so nothing appended: {result.stderr}"
    assert "noncontiguous" not in result.stderr, result.stderr
    assert result.returncode == 0, result.stderr
    assert transcript.read_bytes() == b"AABOX"


@pytest.mark.parametrize("local_only", [False, True], ids=["rewrite", "local-only"])
def test_record_audited_reads_sql_base_and_parts(runtime: Runtime, tmp_path: Path, local_only: bool) -> None:
    _, work, env, dsn, transcript, sid, _ = runtime
    before = transcript.read_text()
    header, entry = before.splitlines(keepends=True)
    rewritten = entry.replace("legacy user turn", "pruned user turn é")
    assert rewritten != entry
    base = header + rewritten[:9]
    rest = rewritten[9:]
    if local_only:
        _ = transcript.write_text(before + '{"type":"message","id":"missing1"}\n')
    _ = subprocess.run(
        ["psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-v", f"path={transcript}",
         "-v", f"base={base}", "-v", f"rest={rest}", "-d", dsn.read_text().strip(), "-f", "-"],
        input="""BEGIN;
INSERT INTO public.omp_session_files (path, content, mtime_ms, byte_len)
VALUES (:'path', :'base', 0, octet_length(:'base'::text) + octet_length(:'rest'::text));
INSERT INTO public.omp_session_files_parts (path, start_offset, content)
VALUES (:'path', octet_length(:'base'::text), :'rest');
COMMIT;
""", text=True, timeout=15, check=True,
    )
    audit = tmp_path / "audit.json"
    _ = audit.write_text(json.dumps({transcript.name: hashlib.sha256(transcript.read_bytes()).hexdigest()}))
    adopter = ["/usr/bin/python3", str(DOTFILES / "scripts/omp-session-adopt.py")]
    adopt_env = env | {"OMP_SESSION_SQL_DSN_FILE": str(dsn)}
    checked = subprocess.run(adopter + ["stored", str(transcript)], cwd=work, env=adopt_env,
                             capture_output=True, text=True, timeout=30, check=False)
    assert checked.returncode == 3, checked.stderr
    admitted = subprocess.run(adopter + ["record-audited", str(transcript), "--audited-digests", str(audit)],
                              cwd=work, env=adopt_env, capture_output=True, text=True, timeout=30, check=False)
    reopened = subprocess.run(adopter + ["stored", str(transcript)], cwd=work, env=adopt_env,
                               capture_output=True, text=True, timeout=30, check=False)
    if local_only:
        assert admitted.returncode == reopened.returncode == 3 and "missing1" in admitted.stderr, admitted
    else:
        assert admitted.returncode == reopened.returncode == 0, admitted.stderr + reopened.stderr
    assert sid in transcript.read_text()


def test_stored_keeps_imported_and_reconciled_digests_across_rewrites(runtime: Runtime) -> None:
    _, work, env, dsn, transcript, _, turn = runtime
    original = transcript.read_text()
    reconciled = original.replace(turn, "first stored rewrite é")
    latest = original.replace(turn, "second stored rewrite ß")
    assert len({original, reconciled, latest}) == 3
    adopter = ["/usr/bin/python3", str(DOTFILES / "scripts/omp-session-adopt.py"), "stored", str(transcript)]
    adopt_env = env | {"OMP_SESSION_SQL_DSN_FILE": str(dsn)}

    def store(body: str) -> None:
        _ = subprocess.run(
            ["psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-v", f"path={transcript}", "-v", f"body={body}",
             "-d", dsn.read_text().strip(), "-f", "-"],
            input="""INSERT INTO public.omp_session_files (path, content, mtime_ms, byte_len)
VALUES (:'path', :'body', 0, octet_length(:'body'::text))
ON CONFLICT (path) DO UPDATE SET content = excluded.content, byte_len = excluded.byte_len;
""", text=True, timeout=15, check=True,
        )

    def check() -> subprocess.CompletedProcess[str]:
        return subprocess.run(adopter, cwd=work, env=adopt_env, capture_output=True, text=True, timeout=30, check=False)

    # Seed the state of an exact import without requiring the private importer in CI.
    store(original)
    first = check()
    assert first.returncode == 0, first.stderr
    store(reconciled)
    rewritten = check()
    assert rewritten.returncode == 0, rewritten.stderr
    _ = transcript.write_text(original + '{"type":"message","id":"local-only"}\n')
    refused = check()
    assert refused.returncode == 3, refused.stderr
    _ = transcript.write_text(reconciled)
    recovered = check()
    assert recovered.returncode == 0, recovered.stderr
    store(latest)
    for content in (reconciled, original):
        _ = transcript.write_text(content)
        checked = check()
        assert checked.returncode == 0, checked.stderr


@requires_importer
@pytest.mark.parametrize("fault", ["changed-byte", "shifted-offset", "missing-part", "extra-part",
                                  "invalid-utf8", "truncated-utf8", "lost-carry", "duplicated-emission"])
def test_batched_part_verification_rolls_back_the_tree(runtime: Runtime, fault: str) -> None:
    _, work, env, dsn, transcript, _, _ = runtime
    importer = Path(env["HOME"]) / ".local/libexec/omp-session-sql/sweep"
    with importer.open("a") as fixture:
        _ = fixture.write("""
_real_write_import_script = write_import_script_with_parts
_trim = trim_incomplete
def write_import_script_with_parts(stream, path, size, mtime_ms):
    import os
    global PART, trim_incomplete
    fault = os.environ["PART_FAULT"]
    if not path.endswith("/child.jsonl"):
        return _real_write_import_script(stream, path, size, mtime_ms)

    def split(buf):
        if fault == "lost-carry":
            buf = buf.removeprefix("€".encode())
        part, carry = _trim(buf)
        return (part + part if fault == "duplicated-emission" and carry else part), carry

    class ModifyCopy:
        def write(self, text):
            fields = text.split("\\t")
            if len(fields) != 3 or fields[0] != path or fields[1] != "0":
                return stream.write(text)
            if fault == "changed-byte":
                text = text.replace("alpha", "Alpha")
            elif fault == "shifted-offset":
                text = "\\t".join((fields[0], "1", fields[2]))
            elif fault == "missing-part":
                return len(text)
            elif fault == "extra-part":
                stream.write(f"{path}\\t{size}\\t\\n")
            return stream.write(text)

    if fault in {"lost-carry", "duplicated-emission"}:
        PART = len(b'{"type":"message","content":"alpha') + 1
        trim_incomplete = split
    return _real_write_import_script(ModifyCopy(), path, size, mtime_ms)
""")
    child = transcript.with_suffix("") / "child.jsonl"
    child.parent.mkdir()
    prefix = b'{"type":"message","content":"alpha'
    body = {"invalid-utf8": b"\xff", "truncated-utf8": b"\xe2\x82"}.get(fault, '€z"}\n'.encode())
    _ = child.write_bytes(prefix + body)
    proc_dir = work / "proc"
    proc_dir.mkdir()
    result = subprocess.run(
        ["/usr/bin/python3", str(DOTFILES / "scripts/omp-session-adopt.py"), "adopt", str(transcript)],
        cwd=work, env=env | {"OMP_SESSION_SQL_DSN_FILE": str(dsn), "OMP_SESSION_LIVE_PROC": str(proc_dir),
                             "AGENTBOX_RUN_BASE": str(work / "boxes"), "PART_FAULT": fault},
        text=True, capture_output=True, timeout=65, check=False,
    )
    expected = (f"cannot import {child}" if fault in {
        "invalid-utf8", "truncated-utf8", "lost-carry", "duplicated-emission",
    } else f"could not import and verify the session tree at {transcript}")
    assert result.returncode == 3 and expected in result.stderr, result
    assert stored_rows(dsn, transcript) == stored_rows(dsn, child) == 0
