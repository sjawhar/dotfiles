#!/usr/bin/env python3
"""Check or adopt file-backed omp session trees before SQL launches; never replace a row."""

import argparse
import fcntl
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import shlex
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Collection, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Protocol, TextIO, TypedDict, cast
from urllib.parse import urlsplit


class Refusal(Exception):
    pass

Part = tuple[int, int, str]
# The row's byte_len as the parts read saw it, and the parts, or None when the layout is broken.
StoredPrefix = tuple[int, list[Part] | None]
PrefixParts = dict[Path, StoredPrefix]


class AdoptedFile(TypedDict):
    size: int
    mtime_ns: int

AdoptionRecords = dict[str, dict[str, AdoptedFile]]



class Importer(Protocol):
    PINNED_BEGIN: str
    header_session_id: Callable[[str], str | None]
    title_of: Callable[[bytes], tuple[str | None, str | None]]
    write_import_script_with_parts: Callable[["CopyRows", str, int, int], tuple[str, int, int, list[Part]]]


UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
NAME = re.compile(rf"^.+_({UUID})\.jsonl$")
# A session file's stem, `<time stamp>_<id>`, as omp's sessionLeaseRoot reads it (oh-my-pi
# packages/coding-agent/src/session/session-storage.ts:392-415 at ecd0e610).
STEM = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-\d{3}Z_([^./\\]+)(?:\.[^/\\]*)?")
ID_TEMPLATE = "00000000-0000-0000-0000-000000000000"
# Folders in a session tree whose .jsonl files are not the session's own: omp's artifact folders,
# and `carry`, where agents keep copies of other transcripts with the originals' old mtimes.
ARTIFACT_DIRS = frozenset({"local", "btw-history", "annotation-drafts", "url-search", "carry"})


def is_id_prefix(key: str) -> bool:
    # As in omp session-storage.ts:1484-1489, complete the canonical ID shape.
    return 0 < len(key) <= len(ID_TEMPLATE) and bool(re.fullmatch(UUID, key + ID_TEMPLATE[len(key):]))


def is_transcript_path(key: str) -> bool:
    return key.endswith(".jsonl") or "/" in key or "\\" in key


def lease_key(path: str) -> str | None:
    """The session id omp keys PATH's SQL lease by: that of its outermost `<stamp>_<id>` part."""
    return next((match[1] for part in Path(path).parts if (match := STEM.fullmatch(part))), None)


def agent_dir(profile_flag: str | None, *, adoption: bool = False) -> Path:
    home = Path.home()
    override_value = os.environ.get("OMP_CONFIG_ROOT", "")
    agent = os.environ.get("PI_CODING_AGENT_DIR", "")
    if adoption:
        override_value = os.environ.get("DOTFILES_OMP_ADOPTION_ROOT", override_value)
        agent = os.environ.get("DOTFILES_OMP_ADOPTION_AGENT_DIR", agent)
    override = Path(os.path.expanduser(override_value))
    root = override if override.is_absolute() else home / (os.environ.get("PI_CONFIG_DIR") or ".omp")
    profile = (profile_flag if profile_flag is not None
               else os.environ.get("OMP_PROFILE", os.environ.get("PI_PROFILE", ""))).strip()
    data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share") / "omp"
    if profile and profile != "default":
        xdg_profile = data / "profiles" / profile
        base = xdg_profile if not override.is_absolute() and xdg_profile.is_dir() else root / "profiles" / profile
        return base / "agent"
    if agent:
        return Path(agent).expanduser()
    return (data if not override.is_absolute() and data.is_dir() else root) / "agent"


def session_root(profile_flag: str | None) -> Path:
    return agent_dir(profile_flag, adoption=True) / "sessions"


def find_local(target: str, custom_dir: Path | None, profile: str | None) -> Path | None:
    if is_transcript_path(target):
        # Keep the path omp opens, not the target of an archive symlink: SQL keys are paths.
        path = Path(os.path.abspath(target))
        return path if path.is_file() else None
    if not re.fullmatch(r"[0-9a-fA-F-]+", target):
        return None
    key = target.lower()
    root = custom_dir or session_root(profile)
    try:
        # Only list project buckets, not their subagent trees. Test the name before stat.
        buckets = [root] if custom_dir else [p for p in root.iterdir() if p.is_dir()]
    except FileNotFoundError:
        return None
    matches: list[Path] = []
    for bucket in buckets:
        try:
            for candidate in bucket.iterdir():
                match = NAME.fullmatch(candidate.name)
                if match and match[1].startswith(key) and candidate.is_file():
                    matches.append(candidate)
        except FileNotFoundError:
            continue  # A bucket may have been archived between the two listings.
    if len(matches) > 1:
        raise Refusal(f"{target} names more than one local transcript; run omp --resume with the full transcript path")
    return Path(os.path.abspath(matches[0])) if matches else None


def quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"

def lock_sql(key: str) -> str:
    return f"SELECT pg_advisory_xact_lock(hashtextextended('dotfiles/omp-session-adopt/' || {key}, 0));\n"



def transient_read_failure(stderr: str) -> bool:
    # Startup failures from libpq or the pooler do not always carry a SQLSTATE.
    if re.search(r"(?m)\b(?:ERROR|FATAL):[ \t]+(?:08[A-Z0-9]{3}|53300|57P0[123])[ \t]*$", stderr):
        return True
    text = stderr.lower()
    return any(reason in text for reason in (
        "instance closed the connection", "server closed the connection unexpectedly",
        "connection refused", "connection reset by peer", "ssl syscall error: eof detected",
        "no more connections allowed", "too many clients already", "too many connections",
        "query_wait_timeout", "server_login_retry",
        "timeout expired",
    ))


def sql(dsn: str, query: str, *, prefix_bytes: int = 0, output: TextIO | None = None) -> list[str]:
    script = ("BEGIN READ ONLY;\nSET LOCAL search_path = pg_catalog, pg_temp;\n"
              + "SET LOCAL restrict_nonsystem_relation_kind = 'view, foreign-table';\n"
              + "SET LOCAL standard_conforming_strings = on;\nSET LOCAL row_security = off;\n"
              + query + "\nCOMMIT;\n")
    budget = host_check_timeout()
    for delay in (0.0, 0.5, 1.0):
        if delay:
            time.sleep(delay)
        if output is not None:
            _ = output.seek(0)
            _ = output.truncate()
        try:
            result = subprocess.run(
                ["psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=sqlstate", "-d", dsn, "-f", "-"],
                input=script, env={**os.environ, "PGCONNECT_TIMEOUT": str(int(budget)), "LC_ALL": "C"},
                stdout=output if output is not None else subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, timeout=budget + prefix_bytes / (1 << 20), check=False,
            )
        except subprocess.TimeoutExpired:
            continue  # These transactions are read-only; a lost response can be retried.
        if result.returncode == 0:
            if output is not None:
                _ = output.seek(0)
                return []
            return [line for line in result.stdout.splitlines() if line]
        if not transient_read_failure(result.stderr):
            break
    raise Refusal("cannot read omp_sessions; run systemctl --user status cloud-sql-proxy-agents-postgres.service on the host")


def indexed_paths(dsn: str, sid: str, *, prefix: bool = False) -> list[Path]:
    return [
        Path(cast(str, json.loads(line)))
        for line in sql(dsn, "SELECT to_json(f.path) FROM public.omp_session_files_ids i "
                        + "JOIN public.omp_session_files f USING (path) "
                        + (f"WHERE i.session_id LIKE {quote(sid + '%')};" if prefix
                           else f"WHERE i.session_id = {quote(sid)};"))
    ]


def store_rows(dsn: str, paths: list[Path], root: Path | None = None, *,
               descendants: Path | None = None) -> dict[Path, tuple[int, int]]:
    names = ",".join(quote(str(path)) for path in paths)
    where = f"path IN ({names})"
    if descendants is not None:
        begin, end = quote(f"{descendants}/"), quote(f"{descendants}0")
        where += f' OR (path COLLATE "C" >= {begin} AND path COLLATE "C" < {end})'
    lock = ""
    if root is not None:
        match = NAME.fullmatch(root.name)
        key = quote(match[1] if match else str(root))
        lock = lock_sql("(SELECT coalesce((SELECT session_id FROM public.omp_session_files_ids "
                        + f"WHERE path = {quote(str(root))}), {key}))")
    result: dict[Path, tuple[int, int]] = {}
    for line in sql(dsn, lock + "SELECT json_build_array(path, mtime_ms, coalesce(byte_len, octet_length(content))) "
                        + f"FROM public.omp_session_files WHERE {where};"):
        path, mtime, size = cast(tuple[str, int, int], json.loads(line))
        result[Path(path)] = (mtime, size)
    return result


def load_importer() -> Importer:
    path = Path.home() / ".local/libexec/omp-session-sql/sweep"
    if not path.is_file():
        raise Refusal(f"importer missing at {path}; run agent-infra's omp-session-sql/install.sh on the host without enabling its sweep")
    loader = importlib.machinery.SourceFileLoader("omp_session_sweep", str(path))
    spec = importlib.util.spec_from_file_location(loader.name, str(path), loader=loader)
    if spec is None:
        raise Refusal(f"cannot load {path}; reinstall it with agent-infra's omp-session-sql/install.sh")
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return cast(Importer, cast(object, module))


def stored_prefix_parts(length: str) -> str:
    # Check the entire layout, but hash only the ranges the local file can compare.
    return f"""(
        SELECT CASE WHEN bool_and(start_offset = end_offset - size AND (kind = 0 OR size > 0))
                         AND max(end_offset) = coalesce(f.byte_len, octet_length(f.content))
            THEN coalesce(jsonb_agg(jsonb_build_array(start_offset, least(size, {length} - start_offset),
                encode(sha256(substr(convert_to(content, 'UTF8'), 1,
                                     least(size, {length} - start_offset)::int)), 'hex'))
                ORDER BY kind, start_offset)
                FILTER (WHERE size > 0 AND start_offset >= 0 AND start_offset < {length}), '[]'::jsonb)
            END
        FROM (
            SELECT *, sum(size) OVER (ORDER BY kind, start_offset) AS end_offset
            FROM (
                SELECT 0 AS kind, 0 AS start_offset, coalesce(f.content, '') AS content,
                       coalesce(octet_length(f.content), 0) AS size
                UNION ALL
                SELECT 1, p.start_offset, p.content, octet_length(p.content)
                FROM public.omp_session_files_parts p WHERE p.path = f.path
            ) AS pieces
        ) AS ordered
    )"""


def store_prefix_parts(dsn: str, lengths: dict[Path, tuple[int, int]]) -> PrefixParts:
    if not lengths:
        return {}
    values = ", ".join(f"({quote(str(path))}, {local}::bigint)" for path, (local, _) in lengths.items())
    # Read the layout and the length the layout is measured against in one transaction, and leave
    # the caller to compare. Pinning the read to a byte_len from the earlier store_rows() dropped
    # the row of every transcript its own session was still appending to, which reached the caller
    # as a missing key and was reported as noncontiguous parts.
    query = (
        f"SELECT json_build_array(f.path, coalesce(f.byte_len, octet_length(f.content)), "
        + f"{stored_prefix_parts('wanted.prefix_len')}) "
        + f"FROM (VALUES {values}) AS wanted(path, prefix_len) "
        + "JOIN public.omp_session_files f USING (path);"
    )
    lines = sql(dsn, query, prefix_bytes=sum(local for local, _ in lengths.values()))
    return {Path(path): (byte_len, parts) for path, byte_len, parts in
            (cast(tuple[str, int, list[Part] | None], json.loads(line)) for line in lines)}


def ensure_local_prefix(path: Path, st: os.stat_result, stored: tuple[int, int], prefix: StoredPrefix | None, *,
                        unchanged: bool = False, remember: bool = False) -> str | None:
    # An append-only transcript can grow between the two reads; measure against what the parts read saw.
    byte_len, parts = prefix if prefix is not None else (stored[1], None)
    if not unchanged and st.st_size > byte_len:
        raise Refusal(f"{path} is larger than its SQL row; reconcile the transcripts before running omp --resume")
    if parts is None:
        raise Refusal(f"{path} has noncontiguous SQL transcript parts or an unverified row; reconcile it before running omp --resume")
    if unchanged:
        if snapshot(path.stat()) != snapshot(st):
            raise Refusal(f"{path} changed during the content check; retry after its writer exits")
        return None
    with path.open("rb") as local:
        before = os.fstat(local.fileno())
        whole = hashlib.sha256() if remember else None
        at = 0
        matches = True
        for offset, size, expected in parts:
            if offset != at or size <= 0 or size > st.st_size - at:
                matches = False
                break
            digest = hashlib.sha256()
            left = size
            while left:
                block = local.read(min(left, 1 << 20))
                if not block:
                    break
                digest.update(block)
                if whole is not None:
                    whole.update(block)
                left -= len(block)
            if left or digest.hexdigest() != expected:
                matches = False
                break
            at += size
        after = os.fstat(local.fileno())

    if snapshot(st) != snapshot(before) or snapshot(st) != snapshot(after):
        raise Refusal(f"{path} changed during the content check; retry after its writer exits")
    if not matches or at != st.st_size:
        raise Refusal(f"{path} content differs from its SQL row; reconcile the transcripts before running omp --resume")
    return whole.hexdigest() if whole is not None else None


def project_dirs(cwd: Path, root: Path) -> list[Path]:
    cwd = cwd.resolve()
    home = Path.home().resolve()
    temp = Path(os.environ.get("TMPDIR") or os.environ.get("TMP") or os.environ.get("TEMP") or "/tmp").resolve()

    def encoded(path: Path) -> str:
        return "" if path == Path(".") else re.sub(r"[/\\:]", "-", str(path))

    dirs = [root / f"--{encoded(cwd.relative_to('/'))}--"]
    if cwd.is_relative_to(home):
        dirs.insert(0, root / ("-" + encoded(cwd.relative_to(home))))
    if cwd.is_relative_to(temp):
        relative = encoded(cwd.relative_to(temp))
        dirs.insert(0, root / ("-tmp" + (f"-{relative}" if relative else "")))
    return list(dict.fromkeys(dirs))


def collect_roots(dirs: list[Path], prefixes: tuple[str, ...] = ()) -> dict[Path, str]:
    roots: dict[Path, str] = {}
    for directory in dirs:
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if (match := NAME.fullmatch(entry.name)) and (
                            not prefixes or match[1].startswith(prefixes)) and entry.is_file():
                        roots[Path(entry.path)] = match[1]
        except FileNotFoundError:
            continue
    return roots


def import_hint(dsn_file: str, selector: str) -> str:
    helper = shlex.quote(str(Path(__file__).resolve()))
    return f"OMP_SESSION_SQL_DSN_FILE={shlex.quote(dsn_file)} {helper} adopt {shlex.quote(selector)}"


def resolve_imports(dsn: str, dsn_file: str, root: Path, dirs: list[Path],
                    cwd: Path, selectors: list[str], *, named_only: bool,
                    custom_session_dir: bool) -> dict[Path, str]:
    prefixes = tuple({key.lower() for key in selectors if is_id_prefix(key.lower())})
    filename_prefixes = {key.lower() for key in selectors
                         if named_only and key and not is_transcript_path(key) and key.lower() not in prefixes}
    index: dict[Path, str] = {}
    if prefixes or filename_prefixes:
        buckets = set(dirs)
        if (prefixes or not custom_session_dir) and root.is_dir():
            buckets.update(path for path in root.iterdir() if path.is_dir())
        index = collect_roots(sorted(buckets), () if filename_prefixes else prefixes)
    selected: dict[Path, str] = {}
    for key in dict.fromkeys(selectors):
        if is_transcript_path(key):
            path = Path(os.path.abspath(cwd / key))
            if path.is_file():
                if match := NAME.fullmatch(path.name):
                    selected[path] = match[1]
                else:
                    require_root_bytes(path, path.stat())
                    sid = load_importer().header_session_id(str(path))
                    if sid and re.fullmatch(UUID, sid):
                        selected[path] = sid
                    else:
                        raise Refusal(f"{path} does not have a valid session ID")
                continue
            if store_rows(dsn, [path]):
                continue
        elif (prefix := key.lower()) in prefixes or prefix in filename_prefixes:
            if prefix in prefixes:
                matches = [(path, sid) for path, sid in index.items() if sid.startswith(prefix)]
            else:
                matches = [(path, sid) for path, sid in index.items() if path.name.lower().startswith(prefix)]
                # omp looks in the launch directory before falling back to other projects.
                scoped = [(path, sid) for path, sid in matches if path.parent == dirs[0]]
                matches = scoped if scoped or custom_session_dir else matches
            if len(matches) > 1:
                names = ", ".join(shlex.quote(str(path)) for path, _ in sorted(matches))
                raise Refusal(f"ambiguous local session selector {key}: {names}; "
                              + "use omp --resume <id-or-transcript-path> to select one transcript")
            if matches:
                path, sid = matches[0]
                selected[path] = sid
                continue
            if prefix in filename_prefixes or indexed_paths(dsn, prefix, prefix=not re.fullmatch(UUID, prefix)):
                continue  # With no local match, omp can still resolve a stored selector.
        else:
            continue  # A continue argument can also be a prompt.
        print(f"omp-session-adopt: local transcript {key} not found; "
              + f"to import it when available run {import_hint(dsn_file, key)}", file=sys.stderr)
    return selected


def recent_roots(roots: dict[Path, str]) -> dict[Path, str]:
    cutoff = time.time_ns() - 14 * 86_400 * 1_000_000_000
    recent: dict[Path, str] = {}
    for path, sid in roots.items():
        try:
            if path.stat().st_mtime_ns >= cutoff:
                recent[path] = sid
        except FileNotFoundError:
            continue
    return recent


def tree_stats(root: Path) -> dict[Path, os.stat_result]:
    stats: dict[Path, os.stat_result] = {}
    pending = [root.with_suffix("")]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name.casefold() not in ARTIFACT_DIRS:
                            pending.append(Path(entry.path))
                    elif entry.name.endswith(".jsonl") and entry.is_file():
                        stats[Path(entry.path)] = entry.stat()
        except FileNotFoundError:
            continue
    stats[root] = root.stat()
    return stats


def require_root_bytes(root: Path, info: os.stat_result) -> None:
    if info.st_size == 0:
        raise Refusal(f"{root} is empty; check the local transcript before resuming")


def adopted_path(root: Path) -> Path:
    # The host and its boxes share ~/.omp even when a launch overrides the agent or session directory.
    key = hashlib.sha256(os.fsencode(root)).hexdigest()
    return Path.home() / ".omp" / "session-adoptions-v1" / f"{key}.json"


def valid_adoption_versions(versions: object) -> bool:
    if not isinstance(versions, dict):
        return False
    for identity in cast(dict[str, object], versions).values():
        if not isinstance(identity, dict):
            return False
        fields = cast(dict[str, object], identity)
        if not isinstance(fields.get("size"), int) or not isinstance(fields.get("mtime_ns"), int):
            return False
    return True


def read_adopted(root: Path) -> tuple[AdoptionRecords, str]:
    target = adopted_path(root)
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(target, flags), encoding="utf-8") as source:
            st = os.fstat(source.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
                return {}, f"ignored adoption record {target}: wrong owner, mode, or file type"
            value = cast(object, json.load(source))
            if isinstance(value, dict) and all(valid_adoption_versions(versions)
                                               for versions in cast(dict[str, object], value).values()):
                return cast(AdoptionRecords, value), ""
            return {}, f"ignored adoption record {target}: expected sets of verified file digests"
    except FileNotFoundError:
        return {}, ""
    except (OSError, ValueError) as error:
        return {}, f"ignored adoption record {target}: {error}"


def local_digest(path: Path, st: os.stat_result) -> str:
    if not stat.S_ISREG(st.st_mode):
        raise Refusal(f"{path} is not a regular transcript")
    with path.open("rb") as source:
        if snapshot(os.fstat(source.fileno())) == snapshot(st):
            digest = hashlib.file_digest(source, "sha256").hexdigest()
            if snapshot(os.fstat(source.fileno())) == snapshot(st):
                return digest
    raise Refusal(f"{path} changed during the content check; retry after its writer exits")


def matches_adopted(path: Path, st: os.stat_result, versions: dict[str, AdoptedFile]) -> bool:
    if not any(identity["size"] == st.st_size for identity in versions.values()):
        return False
    identity = versions.get(local_digest(path, st))
    return identity is not None and identity["size"] == st.st_size


def check_stored_tree(dsn: str, local: Path, remote: Path, rows: dict[Path, tuple[int, int]],
                      stats: dict[Path, os.stat_result], unchanged: Collection[Path], *,
                      remember: bool = False) -> AdoptionRecords:
    require_root_bytes(local, stats[local])
    local_to_remote = {
        path: remote if path == local else remote.with_suffix("") / path.relative_to(local.with_suffix(""))
        for path in stats
    }
    for path, stored in local_to_remote.items():
        if stored not in rows:
            raise Refusal(f"{path} is missing from the stored session tree")
    # A matching record replaces the byte comparison, not the SQL layout check.
    prefixes = store_prefix_parts(dsn, {
        stored: (0 if path in unchanged else stats[path].st_size, rows[stored][1])
        for path, stored in local_to_remote.items()
        if path in unchanged or stats[path].st_size <= rows[stored][1]
    })
    additions: AdoptionRecords = {}
    for path, stored in local_to_remote.items():
        digest = ensure_local_prefix(path, stats[path], rows[stored], prefixes.get(stored),
                                     unchanged=path in unchanged, remember=remember)
        if digest is not None:
            additions[str(path)] = adopted_file(stats[path], digest)
    return additions


def require_matching_tree(dsn: str, local: Path, remote: Path, rows: dict[Path, tuple[int, int]],
                          *, stats: dict[Path, os.stat_result] | None = None, backfill: bool = True) -> None:
    ignored = ""
    try:
        if stats is None:
            stats = tree_stats(local)
        records, ignored = read_adopted(local) if local == remote else ({}, "")
        unchanged = {path for path, st in stats.items() if matches_adopted(path, st, records.get(str(path), {}))}
        additions = check_stored_tree(dsn, local, remote, rows, stats, unchanged,
                                      remember=local == remote and backfill and not ignored)
        if additions:
            try:
                write_adopted(local, additions)
            except (OSError, Refusal) as error:
                print(f"omp-session-adopt: skipped adoption backfill for {local}: {error}", file=sys.stderr)
    except (Refusal, OSError) as error:
        detail = f"; {ignored}" if ignored else ""
        raise Refusal(f"{local}: the stored copy is older or different ({error}{detail}); "
                      + "reconcile the transcripts before resuming; nothing was overwritten") from error


def check_named_trees(dsn: str, named: dict[Path, str], *, backfill: bool = True) -> None:
    for local, sid in named.items():
        exact = store_rows(dsn, [local], descendants=local.with_suffix(""))
        alternatives = (
            indexed_paths(dsn, sid) or
            [Path(cast(str, json.loads(line))) for line in sql(
                dsn, "SELECT to_json(f.path) FROM public.omp_session_files f "
                + f"WHERE right(f.path, 43) = {quote(f'_{sid}.jsonl')};"
            )]
        ) if local not in exact else [local]
        if not alternatives:
            require_root_bytes(local, local.stat())
        for remote in alternatives:
            rows = exact if remote == local else store_rows(
                dsn, [remote], descendants=remote.with_suffix(""),
            )
            require_matching_tree(dsn, local, remote, rows, backfill=backfill)


def host_check_timeout() -> float:
    # Load includes blocked as well as runnable tasks. Keep the grace period bounded.
    cpus = len(os.sched_getaffinity(0))
    return min(300, 60 * max(1, os.getloadavg()[0] / max(1, cpus)))


class Census:
    def __init__(self) -> None:
        self.deadline: float | None = None
        self.budget: float = 0.0

    def run(self, *args: str, input_text: str = "") -> subprocess.CompletedProcess[str]:
        now = time.monotonic()
        if self.deadline is None:
            self.budget = host_check_timeout()
            print(f"omp-session-adopt: checking live sessions (up to {self.budget:.0f} s)…",
                  file=sys.stderr, flush=True)
            self.deadline = now + self.budget
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise self.timed_out()
        try:
            return subprocess.run([str(Path(__file__).with_name("omp-session-live")), *args],
                                  input=input_text, capture_output=True, text=True, timeout=remaining, check=False)
        except subprocess.TimeoutExpired as error:
            raise self.timed_out() from error

    def timed_out(self) -> Refusal:
        return Refusal(f"cannot check live sessions: the host census timed out after {self.budget:.0f} seconds")


def refuse_live_named_resume(selectors: list[str], named: dict[Path, str], census: Census, cwd: Path) -> None:
    # A legacy writer has no SQL lease, even when a sweep already stored its row. omp keys an SQL
    # lease by the outermost `<stamp>_<id>` part of a transcript's path (lease_key), so a
    # subagent's transcript, under its parent's directory, is under its parent's lease, which its
    # own id does not name: such a path is asked about as a path too, which omp-session-live reads
    # by the same rule. A renamed transcript also needs a path probe for its inode and resume argument.
    targets = set(named.values())
    paths = {str(path) for path, sid in named.items()
             if not NAME.fullmatch(path.name) or lease_key(str(path)) not in (None, sid)}
    for selector in selectors:
        if is_id_prefix(selector.lower()):
            if not any(sid.startswith(selector.lower()) for sid in targets):
                targets.add(selector.lower())
        elif selector.endswith(".jsonl"):
            path = os.path.abspath(cwd / selector)
            match = NAME.fullmatch(Path(selector).name)
            if match:
                targets.add(match[1])
            if not match or lease_key(path) not in (None, match[1]):
                paths.add(path)
    for target in [*sorted(targets), *sorted(paths)]:
        result = census.run(target)
        if result.returncode == 0:
            owners = "; ".join(line.replace("\t", ": ", 1) for line in result.stdout.splitlines())
            raise Refusal(f"session {target} is running already ({owners}); resume it after it exits")
        if result.returncode != 1:
            raise Refusal(f"could not check whether session {target} is running; no session was started")


def live_ids(candidates: set[str], census: Census) -> set[str]:
    if not candidates:
        return set()
    result = census.run("--list", "--stdin", input_text="\n".join(candidates) + "\n")
    ids = set(result.stdout.splitlines())
    if result.returncode != 0:
        detail = result.stderr.strip() or f"omp-session-live exited {result.returncode}"
        raise Refusal(f"cannot enumerate live sessions: {detail}")
    if any(not re.fullmatch(UUID, sid) for sid in ids):
        raise Refusal("cannot enumerate live sessions: omp-session-live returned an invalid session ID")
    return ids


def has_moved(path: Path, sid: str, marker_index: Path, machine: str) -> bool:
    for marker in (marker_index / sid, path.with_suffix("") / "agentbox-moved"):
        try:
            if f"from={machine}" in marker.read_text().splitlines():
                return True
        except FileNotFoundError:
            continue
    return False


def prepare(dsn: str, roots: dict[Path, str], marker_index: Path, dry_run: bool, census: Census, *,
            named: Collection[Path] = ()) -> dict[str, int]:
    machine = os.environ.get("AGENTBOX_HOST") or socket.gethostname().split(".")[0]
    counts = dict(trees=len(roots), files=0, ready=0, stored=0, live=0, moved=0, conflicts=0, adopted=0)

    def refused(path: Path, error: Exception) -> None:
        if path in named:
            raise Refusal(f"{path}: {error}") from error
        counts["conflicts"] += 1
        if not dry_run:
            print(f"omp-session-adopt: skipped {path}: {error}", file=sys.stderr)

    if not roots:
        return counts

    # Sweep-era rows may not have an ID index entry. Check the path as well as the ID,
    # and do not read transcript bytes or visit child directories for a stored root.
    paths = ", ".join(quote(str(path)) for path in roots)
    ids = ", ".join(quote(sid) for sid in set(roots.values()))
    known = {cast(str, json.loads(line)) for line in sql(
        dsn, f"SELECT to_json(f.path) FROM public.omp_session_files f WHERE f.path IN ({paths}) "
        + "UNION ALL SELECT to_json(i.session_id) FROM public.omp_session_files_ids i "
        + f"JOIN public.omp_session_files f USING (path) WHERE i.session_id IN ({ids});"
    )}
    local: dict[str, list[Path]] = {}
    for path, sid in roots.items():
        local.setdefault(sid, []).append(path)
    candidates: dict[Path, str] = {}
    for path, sid in roots.items():
        try:
            if str(path) in known or sid in known:
                counts["stored"] += 1
            elif has_moved(path, sid, marker_index, machine):
                counts["moved"] += 1
            elif len(local[sid]) != 1:
                counts["conflicts"] += 1  # Do not pick an arbitrary copy of a duplicated ID.
            else:
                candidates[path] = sid
        except (Refusal, OSError, ValueError) as error:
            refused(path, error)
    if not candidates:
        return counts
    if in_box():
        if dry_run:
            raise Refusal("run the adoption report on the host so it can see every file writer")
        raise host_resume(next(iter(candidates)))
    live = live_ids(set(candidates.values()), census)
    # The retired importer could store a differently located transcript without an
    # ID index entry. Only unresolved idle IDs need this extra legacy name lookup.
    suffixes = ", ".join(quote(f"_{sid}.jsonl") for sid in candidates.values() if sid not in live)
    legacy = {cast(str, json.loads(line)) for line in sql(
        dsn, "SELECT to_json(substr(right(f.path, 43), 2, 36)) FROM public.omp_session_files f "
        + f"WHERE right(f.path, 43) IN ({suffixes});"
    )} if suffixes else set[str]()
    trees: dict[Path, dict[Path, os.stat_result]] = {}
    for path, sid in candidates.items():
        if sid in live:
            counts["live"] += 1
        elif sid in legacy:
            counts["stored"] += 1
        else:
            try:
                trees[path] = tree_stats(path)
            except (Refusal, OSError, ValueError) as error:
                refused(path, error)
    children = [path for root, stats in trees.items() for path in stats if path != root]
    counts["files"] = len(trees) + len(children)
    stored = store_rows(dsn, children) if children else {}
    prefixes = store_prefix_parts(dsn, {
        path: (st.st_size, stored[path][1]) for tree in trees.values() for path, st in tree.items()
        if path in stored and st.st_size <= stored[path][1]
    })
    importer = None
    attempted_import = False
    for root, stats in trees.items():
        try:
            refresh_snapshot = attempted_import
            if not refresh_snapshot:
                check_tree(root, stats, stored, prefixes)
            counts["ready"] += 1
            if not dry_run:
                attempted_import = True
                if importer is None:
                    importer = load_importer()
                imported = import_tree(dsn, root, stats, stored, prefixes, importer,
                                       refresh_snapshot=refresh_snapshot)
                counts["adopted" if imported else "stored"] += 1
        except (Refusal, OSError, ValueError) as error:
            refused(root, error)
    return counts


def in_box() -> bool:
    return bool(os.environ.get("AGENTBOX_BOX")) or Path("/.dockerenv").exists()


def host_resume(path: Path) -> Refusal:
    return Refusal("this session needs host-side adoption; on the host run "
                   + f"agentbox new --dir {shlex.quote(os.getcwd())} -- omp --resume {shlex.quote(str(path))}")


COPY_BATCH_BYTES = 16 << 20
COPY_PAUSE = 1.5
COPY_PARTS = "COPY public.omp_session_files_parts (path, start_offset, content) FROM STDIN;\n"


class CopyRows:
    def __init__(self, output: TextIO):
        self.output: TextIO = output
        self.copying: bool = False
        self.batch_bytes: int = 0
        self.batches: int = 1
        _ = output.write(COPY_PARTS)

    def write(self, text: str) -> int:
        if not self.copying:
            self.copying = text.startswith("COPY ")
        elif text == "\\.\n":
            self.copying = False
        else:
            content = text.split("\t", 2)[-1].removesuffix("\n")
            # The importer escapes backslashes, tabs and line breaks as two-character pairs.
            size = len(content.encode("utf-8")) - content.count("\\") + content.count("\\\\")
            if size > COPY_BATCH_BYTES:
                raise ValueError("a transcript part exceeds the COPY batch limit")
            if self.batch_bytes + size > COPY_BATCH_BYTES:
                _ = self.output.write(f"\\.\nSELECT pg_catalog.pg_sleep({COPY_PAUSE});\n{COPY_PARTS}")
                self.batch_bytes = 0
                self.batches += 1
            _ = self.output.write(text)
            self.batch_bytes += size
        return len(text)

    def finish(self) -> None:
        _ = self.output.write("\\.\n")


@contextmanager
def lock_copy() -> Generator[tuple[int, bool]]:
    # Profiles and custom session directories must share the host's COPY rate.
    directory = Path.home() / ".omp"
    directory.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fcntl.flock(fd, fcntl.LOCK_EX)
            queued = True
        else:
            queued = False
        yield fd, queued
    finally:
        # Closing this fd lets a surviving psql keep the lock after Python exits.
        os.close(fd)


def import_timeout(size: int) -> float:
    # Allow load-sensitive connection/setup overhead plus one second per MiB of source.
    return host_check_timeout() + size / (1 << 20)


@contextmanager
def import_signals() -> Generator[None]:
    def interrupt(signum: int, _frame: object) -> None:
        if signum == signal.SIGALRM:
            raise Refusal("session import exceeded its size-scaled deadline")
        # Unwind subprocess.run too, so a signal during SQL closes the connection.
        raise SystemExit(128 + signum)

    signals = (signal.SIGALRM, signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    previous = {signum: signal.signal(signum, interrupt) for signum in signals}
    timer = signal.setitimer(signal.ITIMER_REAL, 0)
    try:
        yield
    finally:
        _ = signal.setitimer(signal.ITIMER_REAL, 0)
        for signum, handler in previous.items():
            _ = signal.signal(signum, handler)
        _ = signal.setitimer(signal.ITIMER_REAL, *timer)


def remaining_time(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise Refusal("session import exceeded its size-scaled deadline")
    return remaining


def snapshot(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size


def adopted_file(st: os.stat_result, digest: str) -> dict[str, AdoptedFile]:
    return {digest: {"size": st.st_size, "mtime_ns": st.st_mtime_ns}}


def lock_adoptions(fd: int, directory: Path) -> None:
    deadline = time.monotonic() + 5
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError as error:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Refusal(f"timed out locking adoption record directory {directory}") from error
            time.sleep(min(0.05, remaining))


def write_adopted(root: Path, records: AdoptionRecords, *, replace: bool = False) -> None:
    target = adopted_path(root)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        directory = os.fstat(fd)
        if directory.st_uid != os.geteuid() or directory.st_mode & 0o077:
            raise Refusal(f"{target.parent} is not a private adoption-record directory")
        lock_adoptions(fd, target.parent)
        if not replace:
            saved, ignored = read_adopted(root)
            if ignored:
                raise Refusal(ignored)
            for path, versions in records.items():
                prior = saved.setdefault(path, {})
                for digest, identity in versions.items():
                    if digest not in prior:
                        prior[digest] = identity
            records = saved
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, delete=False) as output:
            temporary = Path(output.name)
            try:
                json.dump(records, output)
                output.flush()
                os.fsync(output.fileno())
                os.replace(temporary, target)
                os.fsync(fd)
            finally:
                temporary.unlink(missing_ok=True)
    finally:
        os.close(fd)


def transcript_key(line: str, path: Path) -> tuple[str, str]:
    try:
        value = cast(object, json.loads(line))
    except ValueError as error:
        raise Refusal(f"{path} contains an invalid JSONL entry; reconcile it before recording adoption") from error
    if isinstance(value, dict):
        entry = cast(dict[str, object], value)
        kind, sid = entry.get("type"), entry.get("id")
        if kind == "title":
            return "title", ""
        if isinstance(kind, str) and isinstance(sid, str) and sid:
            return kind, sid
    raise Refusal(f"{path} contains an entry without a type and ID; reconcile it before recording adoption")


def audit_stored_entries(dsn: str, stats: dict[Path, os.stat_result], rows: dict[Path, tuple[int, int]]) -> None:
    names = ",".join(quote(str(path)) for path in stats)
    query = f"""WITH pieces AS (
SELECT f.path, 0 AS kind, 0::bigint AS start_offset,
       coalesce(f.byte_len, octet_length(f.content)) AS total_bytes, coalesce(f.content, '') AS content
FROM public.omp_session_files f WHERE f.path IN ({names})
UNION ALL
SELECT f.path, 1, p.start_offset, coalesce(f.byte_len, octet_length(f.content)), p.content
FROM public.omp_session_files f JOIN public.omp_session_files_parts p USING (path) WHERE f.path IN ({names})
)
SELECT json_build_array(path, start_offset, total_bytes, content)
FROM pieces ORDER BY path COLLATE "C", kind, start_offset;"""
    # Spool the read-only snapshot so a large history never becomes one transcript-sized string.
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as output:
        _ = sql(dsn, query, prefix_bytes=sum(row[1] for row in rows.values()), output=output)
        current: Path | None = None
        seen: Counter[tuple[str, str]] = Counter()
        tail = ""
        offset = 0
        total = 0
        visited: set[Path] = set()

        def finish() -> None:
            if current is None:
                return
            if offset != total:
                raise Refusal(f"{current} has incomplete SQL transcript parts")
            if tail.strip():
                seen[transcript_key(tail, current)] += 1
            if total == 0 and stats[current].st_size == 0:
                return
            sql_headers = [sid for (kind, sid), count in seen.items() if kind == "session" for _ in range(count)]
            if len(sql_headers) != 1:
                raise Refusal(f"{current} has no unique SQL header session ID")
            local_headers = 0
            with current.open(encoding="utf-8") as local:
                for line in local:
                    if not line.strip():
                        continue
                    key = transcript_key(line, current)
                    if key[0] == "session":
                        local_headers += 1
                        if key[1] != sql_headers[0]:
                            raise Refusal(f"{current} header session ID {key[1]!r} is absent from SQL")
                    if seen[key] <= 0:
                        raise Refusal(f"{current} has local-only entry ID {key[1] or key[0]!r}; SQL has no corresponding entry")
                    seen[key] -= 1
            if stats[current].st_size and local_headers != 1:
                raise Refusal(f"{current} has no unique local header session ID")

        for row in output:
            name, start, length, text = cast(tuple[str, int, int, str], json.loads(row))
            path = Path(name)
            if path not in stats:
                raise Refusal(f"SQL entry audit returned an unexpected transcript: {path}")
            if path != current:
                finish()
                if path in visited:
                    raise Refusal(f"{path} SQL transcript parts are out of order")
                visited.add(path)
                seen.clear()
                current, tail, offset, total = path, "", 0, length
            if start != offset or length != total or total != rows[path][1]:
                raise Refusal(f"{path} SQL transcript parts changed or are noncontiguous")
            offset += len(text.encode("utf-8"))
            lines = (tail + text).split("\n")
            tail = lines.pop()
            for line in lines:
                if line.strip():
                    seen[transcript_key(line, path)] += 1
        finish()
        if visited != stats.keys():
            raise Refusal("a local transcript is missing from the SQL entry audit")


def record_audited(dsn: str, root: Path, audit: Path) -> None:
    """Audit entry identities in SQL, then record the exact local bytes checked."""
    stats = tree_stats(root)
    expected = cast(object, json.loads(audit.read_text(encoding="utf-8")))
    names = {str(path.relative_to(root.parent)): path for path in stats}
    if not isinstance(expected, dict) or expected.keys() != names.keys():
        raise Refusal("audited digests must list exactly the local transcripts in this session tree")
    digests = cast(dict[str, object], expected)
    records: AdoptionRecords = {}
    for name, path in names.items():
        digest = local_digest(path, stats[path])
        if digest != digests[name]:
            raise Refusal(f"{path} does not match the audited digest; reconcile the transcripts again")
        records[str(path)] = adopted_file(stats[path], digest)
    rows = store_rows(dsn, list(stats), root)
    _ = check_stored_tree(dsn, root, root, rows, stats, stats.keys())
    audit_stored_entries(dsn, stats, rows)
    for path, st in stats.items():
        if local_digest(path, st) not in records[str(path)]:
            raise Refusal(f"{path} changed during the SQL entry audit")
    write_adopted(root, records)


def nullable(value: str | None) -> str:
    return "NULL" if value is None else quote(value)


def check_tree(root: Path, stats: dict[Path, os.stat_result], stored: dict[Path, tuple[int, int]],
               prefixes: PrefixParts) -> None:
    require_root_bytes(root, stats[root])
    for path in stats:
        if path in stored:
            _ = ensure_local_prefix(path, stats[path], stored[path], prefixes.get(path))


def check_adoption_snapshot(
    dsn: str, root: Path, stats: dict[Path, os.stat_result],
) -> tuple[dict[Path, tuple[int, int]], PrefixParts] | None:
    stored = store_rows(dsn, list(stats), root)
    if root in stored:
        require_matching_tree(dsn, root, root, stored, stats=stats)
        return None
    prefixes = store_prefix_parts(dsn, {
        path: (st.st_size, stored[path][1]) for path, st in stats.items()
        if path in stored and st.st_size <= stored[path][1]
    })
    check_tree(root, stats, stored, prefixes)
    return stored, prefixes


def adopt(dsn: str, root: Path) -> None:
    stats = tree_stats(root)
    checked = check_adoption_snapshot(dsn, root, stats)
    if checked is None:
        return
    stored, prefixes = checked
    if in_box():
        raise host_resume(root)
    importer = load_importer()
    sid = importer.header_session_id(str(root))
    if sid and not NAME.fullmatch(root.name):
        refuse_live_named_resume([], {root: sid}, Census(), root.parent)
    elif sid and sid in live_ids({sid}, Census()):
        raise Refusal(f"{root} is live; after it exits, run omp --resume {shlex.quote(str(root))}")
    _ = import_tree(dsn, root, stats, stored, prefixes, importer)


def import_tree(dsn: str, root: Path, stats: dict[Path, os.stat_result],
                stored: dict[Path, tuple[int, int]], prefixes: PrefixParts, importer: Importer, *,
                refresh_snapshot: bool = False) -> bool:
    if not hasattr(importer, "write_import_script_with_parts"):
        raise Refusal("the session importer is too old; reinstall the sweep from agent-infra's omp-session-sql/install.sh")
    sid = importer.header_session_id(str(root))
    if sid is None or not re.fullmatch(UUID, sid):
        raise Refusal(f"{root} has no valid session ID in its header; check the transcript and run omp --resume with the original file")
    match = NAME.fullmatch(root.name)
    if match and match[1] != sid:
        raise Refusal(f"{root} has session ID {sid} in its header, not {match[1]}; check the original transcript before resuming")
    key = quote(sid)
    adopted: AdoptionRecords = {}
    with import_signals(), lock_copy() as (copy_fd, queued):
        copy_after = time.monotonic() + COPY_PAUSE
        if queued or refresh_snapshot:
            refuse_live_named_resume([], {root: sid}, Census(), root.parent)
            # A previous import can outlast the local and SQL snapshots used to select this tree.
            stats = tree_stats(root)
            if importer.header_session_id(str(root)) != sid:
                raise Refusal(f"{root} changed its session ID during adoption; check the original transcript before resuming")
            checked = check_adoption_snapshot(dsn, root, stats)
            if checked is None:
                return False
            stored, prefixes = checked
        timeout = import_timeout(sum(st.st_size for path, st in stats.items() if path not in stored))
        deadline = time.monotonic() + timeout
        _ = signal.setitimer(signal.ITIMER_REAL, timeout)
        # TemporaryFile uses an unnamed inode (or unlinks it on open). No path
        # can retain transcript data even if this process cannot run cleanup.
        with (tempfile.TemporaryFile(mode="w+", encoding="utf-8", buffering=1 << 20) as payload,
              tempfile.TemporaryFile(mode="w+", encoding="utf-8") as begin,
              tempfile.TemporaryFile(mode="w+", encoding="utf-8") as verify):
            # A regular file feeds psql directly. The transaction cannot begin while
            # Python reads, hashes or escapes a transcript.
            stream = CopyRows(payload)
            manifest: list[str] = []
            for path, before in stats.items():
                quoted = quote(str(path))
                if path in stored:
                    # The byte_len that the parts were measured against, so the import's own
                    # verification still refuses a row that moved after this read.
                    stored_bytes, stored_parts = prefixes[path]
                    manifest.append(f"({quoted}, true, 0, NULL, NULL, {stored_bytes}, "
                                    + f"{quote(json.dumps(stored_parts))}, {before.st_size})")
                    adopted[str(path)] = adopted_file(before, local_digest(path, before))
                    continue
                if not stat.S_ISREG(before.st_mode):
                    raise Refusal(f"{path} is not a regular transcript; check it before running omp --resume again")
                try:
                    with path.open("rb") as source:
                        title, updated = importer.title_of(source.read(8192))
                    _, size, _, parts = importer.write_import_script_with_parts(
                        stream, str(path), before.st_size, before.st_mtime_ns // 1_000_000,
                    )
                    digest = local_digest(path, before)
                except (OSError, ValueError) as error:
                    raise Refusal(f"cannot import {path}: {error}") from error
                adopted[str(path)] = adopted_file(before, digest)
                manifest.append(f"({quoted}, false, {before.st_mtime_ns // 1_000_000}, "
                                + f"{nullable(title)}, {nullable(updated)}, {size}, {quote(json.dumps(parts))}, NULL)")
            stream.finish()
            _ = payload.seek(0)
            # Waiting on entry also covers a prior COPY failure or abrupt client exit.
            cooldown = max(0, copy_after - time.monotonic())
            deadline += (stream.batches - 1) * COPY_PAUSE + cooldown
            _ = signal.setitimer(signal.ITIMER_REAL, remaining_time(deadline))
            if cooldown:
                time.sleep(cooldown)
            for path, before in stats.items():
                if snapshot(path.stat()) != snapshot(before):
                    raise Refusal(f"{path} changed during adoption; close its writer and run omp --resume again")
            values = ",\n".join(manifest)
            # A disconnected client may leave a server backend waiting for a
            # relation lock. Bound server waits independently of our timer.
            budget_ms = min(2_147_483_647, max(1, int(remaining_time(deadline) * 1_000)))
            _ = begin.write(importer.PINNED_BEGIN + f"""
SET TRANSACTION ISOLATION LEVEL READ COMMITTED;
SET LOCAL standard_conforming_strings = on;
SET LOCAL statement_timeout = '{budget_ms}ms';
SET LOCAL lock_timeout = '{min(3_000, budget_ms)}ms';
SET LOCAL idle_in_transaction_session_timeout = '{budget_ms}ms';
{lock_sql(key)}
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM public.omp_session_files_ids i
             JOIN public.omp_session_files f USING (path) WHERE i.session_id = {key})
  THEN RAISE EXCEPTION 'session ID already stored'; END IF;
END $$;
CREATE TEMP TABLE omp_import_manifest (path text PRIMARY KEY, existing boolean, mtime_ms bigint,
  title text, title_updated_at text, byte_len bigint, parts jsonb, prefix_len bigint) ON COMMIT DROP;
INSERT INTO pg_temp.omp_import_manifest VALUES
{values};
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM pg_temp.omp_import_manifest m
             JOIN public.omp_session_files_parts p USING (path) WHERE NOT m.existing)
  THEN RAISE EXCEPTION 'transcript parts already stored'; END IF;
END $$;
INSERT INTO public.omp_session_files (path, content, mtime_ms, title, title_source, title_updated_at, byte_len)
SELECT path, '', mtime_ms, title, CASE WHEN title IS NOT NULL THEN 'transcript' END, title_updated_at, byte_len
FROM pg_temp.omp_import_manifest WHERE NOT existing ORDER BY path;
-- Check the target with ordinary DML before COPY, which would accept a view.
INSERT INTO public.omp_session_files_parts (path, start_offset, content)
SELECT '', 0, '' WHERE false;
""")
            _ = verify.write(f"""
DO $$ BEGIN
  IF EXISTS (
    SELECT 1 FROM pg_temp.omp_import_manifest m LEFT JOIN public.omp_session_files f USING (path)
    WHERE (CASE WHEN m.existing THEN coalesce(f.byte_len, octet_length(f.content)) ELSE f.byte_len END)
            IS DISTINCT FROM m.byte_len
       OR (NOT m.existing AND f.content IS DISTINCT FROM '')
       OR {stored_prefix_parts('coalesce(m.prefix_len, m.byte_len)')} IS DISTINCT FROM m.parts
  ) THEN RAISE EXCEPTION 'stored transcript parts do not match'; END IF;
END $$;
INSERT INTO public.omp_session_files_ids (path, session_id) VALUES ({quote(str(root))}, {key})
ON CONFLICT (path) DO NOTHING;
SELECT 1 / CASE WHEN EXISTS (SELECT 1 FROM public.omp_session_files_ids
  WHERE path = {quote(str(root))} AND session_id = {key}) THEN 1 ELSE 0 END;
COMMIT;
""")
            _ = begin.seek(0)
            _ = verify.seek(0)
            before_fd, after_fd = begin.fileno(), verify.fileno()
            result = subprocess.run(
                ["psql", "-Xq", "-v", "ON_ERROR_STOP=1", "-v", "VERBOSITY=sqlstate", dsn,
                 "-f", f"/dev/fd/{before_fd}", "-f", "-", "-f", f"/dev/fd/{after_fd}"],
                pass_fds=(before_fd, after_fd, copy_fd), stdin=payload, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, text=True, errors="replace",
                timeout=remaining_time(deadline),
                env={**os.environ, "PGCONNECT_TIMEOUT": str(int(host_check_timeout()))}, check=False,
            )
    if result.returncode != 0:
        # Never print server error text: PostgreSQL can quote transcript bytes.
        codes = re.findall(r"(?m)\b(?:ERROR|FATAL):[ \t]+([A-Z0-9]{5})[ \t]*$", result.stderr)
        if "55P03" in codes:
            raise Refusal(f"SQL session store lock timed out while importing {root}; retry after the competing writer exits")
        if "57014" in codes or "25P03" in codes:
            raise Refusal(f"SQL session store deadline exceeded while importing {root}; check the store before retrying")
        raise Refusal(f"could not import and verify the session tree at {root}; check the SQL store and close any other writer, then run omp --resume again")
    try:
        write_adopted(root, adopted, replace=True)
    except (Refusal, OSError) as error:
        raise Refusal(f"imported {root} but could not save its adoption record: {error}") from error
    for path, before in stats.items():
        if snapshot(path.stat()) != snapshot(before):
            raise Refusal(f"{path} changed during adoption; close its writer and run omp --resume again")
    return True


class Arguments(argparse.Namespace):
    mode: str = ""
    target: str = ""
    session_dir: Path | None = None
    profile: str | None = None
    session_root: Path | None = None
    moved_index: Path | None = None
    dry_run: bool = False
    include: list[str] | None = None
    named_only: bool = False
    verify_only: bool = False
    audited_digests: Path | None = None


def try_import_scope() -> int | None:
    """Return the adopter status, or None if systemd never started it."""
    ready, worker = socket.socketpair()
    with ready, worker:
        fd = worker.fileno()
        try:
            proc = subprocess.Popen(
                ["systemd-run", "--user", "--scope", "--quiet", "-p", "CPUWeight=1000",
                 "--expand-environment=no", "--", sys.executable, *sys.argv],
                env={**os.environ, "OMP_SESSION_IMPORT_SCOPE": "1", "OMP_SESSION_SCOPE_READY_FD": str(fd)},
                pass_fds=(fd,),
            )
        except OSError:
            return None
        with proc:
            worker.close()
            ready.settimeout(3)
            # Until the parent acknowledges readiness, the worker cannot read
            # or write the store. A timed-out scope can be replaced safely.
            try:
                if ready.recv(1) == b"1":
                    ready.sendall(b"1")
                else:
                    proc.kill()
                    return None
            except OSError:
                proc.kill()
                return None
            status = proc.wait()
            return status if status >= 0 else 128 - status



def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("mode", choices=("adopt", "stored", "stored-id", "locate", "prepare", "all", "record-audited"))
    _ = parser.add_argument("target", nargs="?", default=".")
    _ = parser.add_argument("--session-dir", type=Path)
    _ = parser.add_argument("--profile")
    _ = parser.add_argument("--session-root", type=Path)
    _ = parser.add_argument("--moved-index", type=Path)
    _ = parser.add_argument("--dry-run", action="store_true")
    _ = parser.add_argument("--include", action="append")
    _ = parser.add_argument("--named-only", action="store_true",
                            help="prepare only the named trees, not the workspace's recent sessions")
    _ = parser.add_argument("--verify-only", action="store_true")
    _ = parser.add_argument("--audited-digests", type=Path,
                            help="for record-audited: map transcript paths relative to the root's directory to SHA-256 digests")
    args = parser.parse_intermixed_args(namespace=Arguments())
    try:
        if (ready_fd := os.environ.pop("OMP_SESSION_SCOPE_READY_FD", None)) is not None:
            with socket.socket(fileno=int(ready_fd)) as notify:
                notify.sendall(b"1")
                if notify.recv(1) != b"1":
                    return 1
        if (args.mode in ("adopt", "prepare") and not (args.dry_run or args.verify_only or in_box())
                and os.environ.get("OMP_SESSION_IMPORT_SCOPE") != "1"):
            for _attempt in range(2):
                status = try_import_scope()
                if status is not None:
                    return status
            print("omp-session-adopt: CPUWeight scope unavailable; continuing without it", file=sys.stderr)
        if args.mode == "locate":
            path = find_local(args.target, args.session_dir, args.profile)
            if path:
                print(path)
            return 0
        dsn_file = os.environ.get("OMP_SESSION_SQL_DSN_FILE")
        if args.mode == "all" and not args.dry_run:
            raise Refusal("box-wide adoption is a report only; run omp-session-adopt.py all --dry-run")
        if not dsn_file:
            raise Refusal("no session database connection file; check the host's omp-session-dsn.timer")
        dsn = Path(dsn_file).read_text().strip()
        url = urlsplit(dsn)
        if (url.scheme != "postgres" or url.hostname != "127.0.0.1" or url.port != 5432
                or not url.username or url.password is not None or url.path != "/omp_sessions"
                or url.query != "sslmode=disable" or url.fragment):
            raise Refusal(f"{dsn_file} is not the passwordless loopback session store URL; run systemctl --user start omp-session-dsn.service on the host")
        if args.mode in ("prepare", "all"):
            census = Census()
            root = args.session_root or session_root(args.profile)
            index = args.moved_index or Path.home() / ".omp/agentbox-moved"
            if args.mode == "all":
                dirs = [path for path in root.iterdir() if path.is_dir()]
            else:
                dirs = ([Path(os.path.abspath(args.session_dir))] if args.session_dir
                        else project_dirs(Path(args.target), root))
            named = resolve_imports(dsn, dsn_file, root, dirs, Path(args.target).resolve(), args.include or [],
                                    named_only=args.named_only, custom_session_dir=args.session_dir is not None)
            if args.mode == "prepare" and not (args.dry_run or args.verify_only or in_box()):
                refuse_live_named_resume(args.include or [], named, census, Path(args.target).resolve())
            check_named_trees(dsn, named, backfill=not args.dry_run)
            if args.verify_only:
                return 0
            if args.mode == "all":
                local_roots = collect_roots(dirs)
            elif not args.named_only:
                local_roots = recent_roots(collect_roots(dirs)) | named
            elif named:
                # Keep the duplicate-ID check without importing unrelated workspace trees.
                local_roots = recent_roots(collect_roots(dirs, tuple(named.values()))) | named
            else:
                local_roots = {}
            counts = prepare(dsn, local_roots, index, args.dry_run, census, named=named.keys())
            if args.dry_run:
                print(json.dumps(counts))
            else:
                print(dirs[0])
            return 0
        if args.mode == "stored-id":
            paths = indexed_paths(dsn, args.target)
            if len(paths) != 1:
                return 1
            print(paths[0])
            return 0
        if args.mode == "stored":
            path = Path(args.target)
            rows = store_rows(dsn, [path], descendants=path.with_suffix("") if path.is_file() else None)
            if path not in rows:
                return 1
            if path.is_file():
                require_matching_tree(dsn, path, path, rows)
            return 0
        if args.mode == "record-audited":
            if args.audited_digests is None or args.dry_run or args.verify_only:
                raise Refusal("record-audited requires --audited-digests and writes an adoption record")
            root = Path(os.path.abspath(args.target))
            record_audited(dsn, root, args.audited_digests)
            return 0
        path = find_local(args.target, args.session_dir, args.profile)
        if path:
            adopt(dsn, path)
            print(path)
        return 0
    except (Refusal, OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"omp-session-adopt: {error}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.dont_write_bytecode = True  # The installed importer can be on a read-only bind mount.
    raise SystemExit(main())
