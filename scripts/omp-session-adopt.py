#!/usr/bin/env python3
"""Check or adopt file-backed omp session trees before SQL launches; never replace a row."""

import argparse
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import shlex
import socket
import stat
import subprocess
import sys
from pathlib import Path
from typing import Callable, Protocol, cast
from urllib.parse import urlsplit


class Refusal(Exception):
    pass


class Importer(Protocol):
    PINNED_BEGIN: str
    header_session_id: Callable[[str], str | None]
    write_import_script: Callable[["ImportStream", str, int, int], tuple[str, int, int]]


UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
NAME = re.compile(rf"^.+_({UUID})\.jsonl$")


def session_root(profile_flag: str | None) -> Path:
    home = Path.home()
    override = Path(os.path.expanduser(os.environ.get("DOTFILES_OMP_ADOPTION_ROOT",
                                                       os.environ.get("OMP_CONFIG_ROOT", ""))))
    root = override if override.is_absolute() else home / (os.environ.get("PI_CONFIG_DIR") or ".omp")
    profile = (profile_flag if profile_flag is not None
               else os.environ.get("OMP_PROFILE", os.environ.get("PI_PROFILE", ""))).strip()
    agent = os.environ.get("DOTFILES_OMP_ADOPTION_AGENT_DIR", os.environ.get("PI_CODING_AGENT_DIR", ""))
    data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share") / "omp"
    if profile and profile != "default":
        xdg_profile = data / "profiles" / profile
        base = xdg_profile if not override.is_absolute() and xdg_profile.is_dir() else root / "profiles" / profile
        return base / "agent/sessions"
    if agent:
        return Path(agent).expanduser() / "sessions"
    return (data if not override.is_absolute() and data.is_dir() else root) / "agent/sessions"


def find_local(target: str, custom_dir: Path | None, profile: str | None) -> Path | None:
    if target.endswith(".jsonl"):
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



def sql(dsn: str, query: str) -> list[str]:
    result = subprocess.run(
        ["psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-d", dsn, "-f", "-"],
        input=("BEGIN READ ONLY;\nSET LOCAL search_path = pg_catalog, pg_temp;\n"
               + "SET LOCAL restrict_nonsystem_relation_kind = 'view, foreign-table';\n"
               + "SET LOCAL standard_conforming_strings = on;\nSET LOCAL row_security = off;\n"
               + query + "\nCOMMIT;\n"),
        env={**os.environ, "PGCONNECT_TIMEOUT": "5"},
        capture_output=True, text=True, timeout=15, check=False,
    )
    if result.returncode != 0:
        raise Refusal("cannot read omp_sessions; run systemctl --user status cloud-sql-proxy-agents-postgres.service on the host")
    return [line for line in result.stdout.splitlines() if line]


def indexed_paths(dsn: str, sid: str, *, prefix: bool = False) -> list[Path]:
    return [
        Path(cast(str, json.loads(line)))
        for line in sql(dsn, "SELECT to_json(f.path) FROM public.omp_session_files_ids i "
                        + "JOIN public.omp_session_files f USING (path) "
                        + (f"WHERE i.session_id LIKE {quote(sid + '%')};" if prefix
                           else f"WHERE i.session_id = {quote(sid)};"))
    ]


def store_rows(dsn: str, paths: list[Path], root: Path | None = None,
               dirs: list[Path] | None = None) -> dict[Path, tuple[int, int]]:
    names = ",".join(quote(str(path)) for path in paths)
    matches = [f"path IN ({names})"] if names else []
    for directory in dirs or ():
        start, end = quote(f"{directory}/"), quote(f"{directory}0")
        matches.append(f"(path COLLATE \"C\" >= {start} AND path COLLATE \"C\" < {end})")
    lock = ""
    if root is not None:
        match = NAME.fullmatch(root.name)
        key = quote(match[1] if match else str(root))
        lock = lock_sql("(SELECT coalesce((SELECT session_id FROM public.omp_session_files_ids "
                        + f"WHERE path = {quote(str(root))}), {key}))")
    result: dict[Path, tuple[int, int]] = {}
    for line in sql(dsn, lock + "SELECT json_build_array(path, mtime_ms, coalesce(byte_len, octet_length(content))) "
                        + "FROM public.omp_session_files WHERE " + " OR ".join(matches) + ";"):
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


def matching_metadata(st: os.stat_result, row: tuple[int, int]) -> bool:
    return (st.st_mtime_ns // 1_000_000, st.st_size) == row


def store_digests(dsn: str, same: dict[Path, tuple[int, int]]) -> dict[Path, str]:
    if not same:
        return {}
    # Use the same UTF-8 byte stream as the importer: inline content, then ordered parts.
    # Match the metadata too, so changes between the two reads are not accepted.
    values = ", ".join(f"({quote(str(path))}, {mtime}::bigint, {size}::bigint)"
                       for path, (mtime, size) in same.items())
    query = (
        "SELECT json_build_array(f.path, encode(sha256(convert_to(coalesce(f.content, '') || "
        + "coalesce((SELECT string_agg(p.content, '' ORDER BY p.start_offset) "
        + "FROM public.omp_session_files_parts p WHERE p.path = f.path), ''), 'UTF8')), 'hex')) "
        + f"FROM (VALUES {values}) AS wanted(path, mtime_ms, byte_len) "
        + "JOIN public.omp_session_files f USING (path, mtime_ms) "
        + "WHERE coalesce(f.byte_len, octet_length(f.content)) = wanted.byte_len;"
    )
    return {Path(path): digest for path, digest in
            (cast(tuple[str, str], json.loads(line)) for line in sql(dsn, query))}


def ensure_unchanged(path: Path, st: os.stat_result, stored: tuple[int, int], digest: str | None) -> None:
    stored_ms, stored_bytes = stored
    if st.st_mtime_ns // 1_000_000 > stored_ms:
        reason = "newer than"
    elif st.st_size > stored_bytes:
        reason = "larger than"
    elif st.st_size < stored_bytes:
        reason = "shorter than"
    elif matching_metadata(st, stored):
        with path.open("rb") as local:
            before = os.fstat(local.fileno())
            local_digest = hashlib.file_digest(local, "sha256").hexdigest()
            after = os.fstat(local.fileno())
        def snapshot(info: os.stat_result) -> tuple[int, int, int, int]:
            return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size
        if snapshot(st) != snapshot(before) or snapshot(st) != snapshot(after):
            raise Refusal(f"{path} changed during the content check; retry after its writer exits")
        if digest is None:
            raise Refusal(f"could not verify {path} against its SQL row; retry after its writer exits")
        if digest != local_digest:
            raise Refusal(f"{path} content differs from its SQL row; reconcile the transcripts before running omp --resume")
        return
    else:
        return
    raise Refusal(f"{path} is {reason} its SQL row; run omp --resume only after reconciling the local file and the stored conversation")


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


def collect_roots(dirs: list[Path], ids: set[str] | None = None, prefix: str = "") -> list[Path]:
    roots: list[Path] = []
    for directory in dirs:
        try:
            roots.extend(p for p in directory.iterdir()
                         if (match := NAME.fullmatch(p.name))
                         and (ids is None or match[1] in ids or (prefix and match[1].startswith(prefix)))
                         and p.is_file())
        except FileNotFoundError:
            continue
    return roots


def auto_resume(config: Path) -> bool:
    active = False
    for path in [config, *(Path(p) for p in os.environ.get("PI_CONFIG_FILES", "").split(":") if p)]:
        if not path.is_file():
            continue
        result = subprocess.run(["yq", "-r", ".autoResume", str(path)], capture_output=True,
                                text=True, timeout=10, check=False)
        if result.returncode != 0:
            raise Refusal(f"cannot read autoResume from {path}; check the profile configuration")
        if (value := result.stdout.strip()) in ("true", "false"):
            active = value == "true"
    return active


def find_possible(session_root: Path, ids: set[str], prefix: str) -> list[Path]:
    if (not ids and not prefix) or not session_root.is_dir():
        return []
    return collect_roots([p for p in session_root.iterdir() if p.is_dir()], ids, prefix)



def tree_stats(root: Path) -> dict[Path, os.stat_result]:
    stats: dict[Path, os.stat_result] = {}
    pending = [root.with_suffix("")]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(Path(entry.path))
                    elif entry.name.endswith(".jsonl") and entry.is_file():
                        stats[Path(entry.path)] = entry.stat()
        except FileNotFoundError:
            continue
    stats[root] = root.stat()
    return stats


def live_ids(candidates: set[str]) -> set[str]:
    if not candidates:
        return set()
    env = os.environ.copy()
    result = subprocess.run([str(Path(__file__).with_name("omp-session-live")), "--list", "--stdin"],
                            input="\n".join(candidates) + "\n",
                            env=env, capture_output=True, text=True, timeout=60, check=False)
    ids = set(result.stdout.splitlines())
    if result.returncode != 0 or any(not re.fullmatch(UUID, sid) for sid in ids):
        raise Refusal("cannot enumerate live sessions; run omp-session-live --list on the host before retrying")
    return ids


def has_moved(path: Path, sid: str, marker_index: Path, machine: str) -> bool:
    for marker in (marker_index / sid, path.with_suffix("") / "agentbox-moved"):
        try:
            if f"from={machine}" in marker.read_text().splitlines():
                return True
        except FileNotFoundError:
            continue
    return False


def reconcile(dsn: str, roots: list[Path], named: Path | None, marker_index: Path, dry_run: bool,
              scan_ranges: list[Path], *, unnamed: bool) -> dict[str, int]:
    machine = os.environ.get("AGENTBOX_HOST") or socket.gethostname().split(".")[0]
    ranges = tuple(f"{directory}/" for directory in scan_ranges)
    blockers: list[str] = []
    counts = dict(trees=len(roots), files=0, ready=0, stored=0, live=0, moved=0, conflicts=0, adopted=0)
    trees: dict[Path, dict[Path, os.stat_result]] = {}
    names: dict[str, list[Path]] = {}
    for root in roots:
        match = NAME.fullmatch(root.name)
        if match and has_moved(root, match[1], marker_index, machine):
            if root == named:
                raise Refusal(f"{root} moved off this machine; resume it on the destination in its agentbox-moved marker")
            counts["moved"] += 1
            continue
        if match:
            names.setdefault(match[1], []).append(root)
        trees[root] = tree_stats(root)
    duplicates = {sid: paths for sid, paths in names.items() if len(paths) > 1}
    if duplicates:
        if not dry_run:
            for sid, copies in duplicates.items():
                error = duplicate_refusal(sid, copies)
                if not unnamed:
                    raise error
                blockers.append(str(error))
                for path in copies:
                    del trees[path]
        counts["duplicate_ids"] = len(duplicates)
    paths = list(dict.fromkeys(path for stats in trees.values() for path in stats))
    counts["files"] = len(paths)
    exact = [path for path in paths if not str(path).startswith(ranges)] if ranges else paths
    stored = store_rows(dsn, exact, dirs=scan_ranges) if paths else {}
    digests = store_digests(dsn, {path: stored[path] for stats in trees.values() for path, st in stats.items()
                                  if path in stored and matching_metadata(st, stored[path])})
    pending: list[Path] = []
    candidates: dict[Path, str] = {}
    for root, stats in trees.items():
        try:
            check_tree(root, stats, stored, digests)
        except Refusal as error:
            problem = str(error)
        else:
            if root in stored:
                counts["stored"] += 1
                continue
            problem = ""
        candidates[root] = problem
    boxed = in_box()
    if candidates and boxed and not dry_run and not unnamed:
        raise host_resume(next(iter(candidates)))
    candidate_ids: dict[Path, str] = {}
    importer: Importer | None = None
    live: set[str] = set()
    if not boxed:
        for path, problem in candidates.items():
            if match := NAME.fullmatch(path.name):
                candidate_ids[path] = match[1]
            elif not dry_run and not problem:
                importer = importer or load_importer()
                sid = importer.header_session_id(str(path))
                if sid and re.fullmatch(UUID, sid):
                    candidate_ids[path] = sid
        live = live_ids(set(candidate_ids.values()))
    for root, problem in candidates.items():
        if candidate_ids.get(root) in live:
            counts["live"] += 1
            if not dry_run:
                error = f"{root} is live; after it exits, run omp --resume {shlex.quote(str(root))}"
                if not unnamed:
                    raise Refusal(error)
                blockers.append(error)
            continue
        if problem:
            counts["conflicts"] += 1
            if not dry_run:
                error = f"{problem}; after reconciling the transcripts, run omp --resume {shlex.quote(str(root))}"
                if not unnamed:
                    raise Refusal(error)
                blockers.append(error)
            continue
        if boxed and not dry_run:
            blockers.append(str(host_resume(root)))
            continue
        counts["ready"] += 1
        pending.append(root)
    if not dry_run and pending:
        importer = importer or load_importer()
        for root in pending:
            try:
                import_tree(dsn, root, trees[root], stored, importer)
            except Refusal as error:
                if not unnamed:
                    raise
                blockers.append(f"{error}; check {root}")
            else:
                counts["adopted"] += 1
    if blockers:
        raise Refusal("unnamed resume refused; run omp --resume <id> for the intended session:\n  "
                      + "\n  ".join(blockers))
    return counts


def in_box() -> bool:
    return bool(os.environ.get("AGENTBOX_BOX")) or Path("/.dockerenv").exists()


def host_resume(path: Path) -> Refusal:
    return Refusal("this session needs host-side adoption; on the host run "
                   + f"agentbox new --dir {shlex.quote(os.getcwd())} -- omp --resume {shlex.quote(str(path))}")


def duplicate_refusal(sid: str, copies: list[Path]) -> Refusal:
    paths = ", ".join(shlex.quote(str(path)) for path in copies)
    return Refusal(f"duplicate session ID {sid}: {paths}; reconcile the copies before running omp --resume {sid}")


class ImportStream:
    """Keep the installed importer's COPY and digest check but suppress its per-file COMMIT."""

    def __init__(self, write: Callable[[str], int]):
        self.write_to_pipe: Callable[[str], int] = write

    def write(self, text: str) -> int:
        # COPY data may itself end with those characters. Only the digest SQL block commits.
        if text.startswith("DO $$"):
            text = text.removesuffix("COMMIT;\n")
        return self.write_to_pipe(text)


def check_tree(root: Path, stats: dict[Path, os.stat_result], stored: dict[Path, tuple[int, int]],
               digests: dict[Path, str]) -> None:
    for path in stats:
        if path in stored:
            ensure_unchanged(path, stats[path], stored[path], digests.get(path))
        elif root in stored:
            raise Refusal(f"{path} is missing from the stored session tree; reconcile it with SQL before running omp --resume again")
        elif stats[path].st_size == 0:
            raise Refusal(f"{path} is empty; check the local transcript before resuming")


def adopt(dsn: str, root: Path) -> None:
    stats = tree_stats(root)
    stored = store_rows(dsn, list(stats), root)
    digests = store_digests(dsn, {path: stored[path] for path, st in stats.items()
                                  if path in stored and matching_metadata(st, stored[path])})
    check_tree(root, stats, stored, digests)
    if root not in stored:
        if in_box():
            raise host_resume(root)
        importer = load_importer()
        sid = importer.header_session_id(str(root))
        if sid and sid in live_ids({sid}):
            raise Refusal(f"{root} is live; after it exits, run omp --resume {shlex.quote(str(root))}")
        import_tree(dsn, root, stats, stored, importer)


def import_tree(dsn: str, root: Path, stats: dict[Path, os.stat_result],
                stored: dict[Path, tuple[int, int]], importer: Importer) -> None:
    sid = importer.header_session_id(str(root))
    if sid is None or not re.fullmatch(UUID, sid):
        raise Refusal(f"{root} has no valid session ID in its header; check the transcript and run omp --resume with the original file")
    match = NAME.fullmatch(root.name)
    if match and match[1] != sid:
        raise Refusal(f"{root} has session ID {sid} in its header, not {match[1]}; check the original transcript before resuming")
    begin, importer.PINNED_BEGIN = importer.PINNED_BEGIN, ""
    key = quote(sid)
    with subprocess.Popen(
        ["psql", "-Xq", "-v", "ON_ERROR_STOP=1", dsn, "-f", "-"],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        encoding="utf-8", env={**os.environ, "PGCONNECT_TIMEOUT": "5"},
    ) as proc:
        assert proc.stdin is not None
        try:
            _ = proc.stdin.write(begin + "SET TRANSACTION ISOLATION LEVEL READ COMMITTED;\n"
                 + "SET LOCAL standard_conforming_strings = on;\n"
                 + lock_sql(key)
                 + "DO $$ BEGIN IF EXISTS (SELECT 1 FROM public.omp_session_files_ids i "
                 + "JOIN public.omp_session_files f USING (path) "
                 + f"WHERE i.session_id = {key}) THEN RAISE EXCEPTION 'session ID already stored'; END IF; END $$;\n")
            stream = ImportStream(proc.stdin.write)
            for path, before in stats.items():
                quoted = quote(str(path))
                mtime = before.st_mtime_ns // 1_000_000
                if path in stored:
                    _ = proc.stdin.write("SELECT 1 / CASE WHEN EXISTS (SELECT 1 FROM public.omp_session_files "
                         + f"WHERE path = {quoted} AND mtime_ms >= {mtime}) THEN 1 ELSE 0 END;\n")
                    continue
                # Reserve the path before the importer's DELETE. A writer that won the path
                # aborts the whole transaction rather than losing its newly written row.
                if not stat.S_ISREG(before.st_mode) or before.st_size == 0:
                    raise Refusal(f"{path} is empty or not a transcript; check it before running omp --resume again")
                _ = proc.stdin.write("INSERT INTO public.omp_session_files (path, content, mtime_ms, byte_len) "
                     + f"VALUES ({quoted}, '', {mtime}, 0);\n")
                _ = importer.write_import_script(stream, str(path), before.st_size, mtime)
                after = path.stat()
                if (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_size) != (
                        after.st_dev, after.st_ino, after.st_mtime_ns, after.st_size):
                    raise Refusal(f"{path} changed during adoption; close its writer and run omp --resume again")
            _ = proc.stdin.write("INSERT INTO public.omp_session_files_ids (path, session_id) "
                 + f"VALUES ({quote(str(root))}, {key}) "
                 + "ON CONFLICT (path) DO UPDATE SET session_id = excluded.session_id;\nCOMMIT;\n")
            proc.stdin.close()
            status = proc.wait(timeout=1800)
        except (OSError, ValueError, Refusal, subprocess.TimeoutExpired):
            proc.kill()
            raise
    if status != 0:
        raise Refusal(f"could not import and verify the session tree at {root}; check the SQL store and close any other writer, then run omp --resume again")
    importer.PINNED_BEGIN = begin


class Arguments(argparse.Namespace):
    mode: str = ""
    target: str = ""
    session_dir: Path | None = None
    profile: str | None = None
    session_root: Path | None = None
    moved_index: Path | None = None
    named: str = ""
    dry_run: bool = False
    possible_id: list[str] | None = None
    may_resume: bool = False
    fresh: bool = False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("mode", choices=("adopt", "stored", "stored-id", "locate", "prepare", "all"))
    _ = parser.add_argument("target", nargs="?", default=".")
    _ = parser.add_argument("--session-dir", type=Path)
    _ = parser.add_argument("--profile")
    _ = parser.add_argument("--session-root", type=Path)
    _ = parser.add_argument("--moved-index", type=Path)
    _ = parser.add_argument("--named", default="")
    _ = parser.add_argument("--dry-run", action="store_true")
    _ = parser.add_argument("--possible-id", action="append")
    _ = parser.add_argument("--may-resume", action="store_true")
    _ = parser.add_argument("--fresh", action="store_true")
    args = parser.parse_intermixed_args(namespace=Arguments())
    try:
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
            root = args.session_root or session_root(args.profile)
            index = args.moved_index or Path.home() / ".omp/agentbox-moved"
            if args.mode == "all":
                dirs = [path for path in root.iterdir() if path.is_dir()]
                named = None
            else:
                dirs = ([Path(os.path.abspath(args.session_dir))] if args.session_dir
                        else project_dirs(Path(args.target), root))
                named = None
            roots: list[Path] = []
            extra: set[Path] = set()
            if args.mode == "prepare":
                for_directory: list[Path] = []
                prefix = args.named.lower() if re.fullmatch(r"[0-9a-fA-F-]+", args.named) else ""
                ids: set[str] = set(args.possible_id or ()) if not args.named else set()
                if args.named.endswith(".jsonl"):
                    named = find_local(args.named, args.session_dir, args.profile)
                    if named is not None and (id_match := NAME.fullmatch(named.name)):
                        ids.add(id_match[1])
                if not args.fresh and (prefix or ids or named is not None):
                    roots = find_possible(root, ids, prefix)
                    if args.session_dir:
                        roots.extend(path for path in collect_roots(dirs, ids, prefix) if path not in roots)
                    extra.update(roots)
                if args.fresh:
                    named = None
                    prefix = ""
                if prefix:
                    matches = set(roots)
                    whole_id = bool(re.fullmatch(UUID, prefix))
                    matches.update(
                        path for path in indexed_paths(dsn, prefix, prefix=not whole_id)
                        if path.parent in dirs or path.is_relative_to(root)
                    )
                    if len(matches) > 1:
                        copies = sorted(matches)
                        if re.fullmatch(UUID, prefix):
                            raise duplicate_refusal(prefix, copies)
                        paths = ", ".join(shlex.quote(str(path)) for path in copies)
                        raise Refusal(f"ambiguous session ID prefix {prefix}: {paths}; run omp --resume with the full session ID")
                    if matches:
                        named = next(iter(matches))
                        if named.is_file() and named not in roots:
                            roots.append(named)
                            extra.add(named)
                elif named is not None and named not in roots:
                    roots.append(named)
                    extra.add(named)
                elif args.named.endswith(".jsonl") and not args.fresh and named is None:
                    named = Path(os.path.abspath(args.named))
                if named is None and not args.fresh and not re.fullmatch(UUID, prefix) and (
                        args.may_resume or (not args.named and auto_resume(root.parent / "config.yml"))):
                    roots.extend(path for path in collect_roots(dirs) if path not in extra)
                    for_directory = dirs
            else:
                roots = collect_roots(dirs)
                for_directory = []
            ranges = [root] if args.mode == "all" else for_directory
            counts = reconcile(dsn, roots, named, index, args.dry_run, ranges, unnamed=bool(for_directory))
            if args.mode == "all" or args.dry_run:
                print(json.dumps(counts))
            else:
                print(dirs[0])
                if named is not None:
                    print(named)
            return 0
        if args.mode == "stored-id":
            paths = indexed_paths(dsn, args.target)
            if len(paths) != 1:
                return 1
            print(paths[0])
            return 0
        if args.mode == "stored":
            path = Path(args.target)
            stored = store_rows(dsn, [path]).get(path)
            if stored is None:
                return 1
            if path.is_file():
                st = path.stat()
                digest = store_digests(dsn, {path: stored}).get(path) if matching_metadata(st, stored) else None
                ensure_unchanged(path, st, stored, digest)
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
