#!/usr/bin/env python3
"""Import one file-backed omp session before its first SQL resume; never replace a row."""

import argparse
import importlib.machinery
import importlib.util
import json
import os
import re
import shlex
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


def indexed_paths(dsn: str, sid: str) -> list[Path]:
    return [
        Path(cast(str, json.loads(line)))
        for line in sql(dsn, "SELECT to_json(f.path) FROM public.omp_session_files_ids i "
                        + "JOIN public.omp_session_files f USING (path) "
                        + f"WHERE i.session_id = {quote(sid)};")
    ]


def store_rows(dsn: str, paths: list[Path], root: Path | None = None) -> dict[Path, tuple[int, int]]:
    names = ",".join(quote(str(path)) for path in paths)
    lock = ""
    if root is not None:
        match = NAME.fullmatch(root.name)
        key = quote(match[1] if match else str(root))
        lock = lock_sql("(SELECT coalesce((SELECT session_id FROM public.omp_session_files_ids "
                        + f"WHERE path = {quote(str(root))}), {key}))")
    result: dict[Path, tuple[int, int]] = {}
    for line in sql(dsn, lock + "SELECT json_build_array(path, mtime_ms, coalesce(byte_len, octet_length(content))) "
                        + f"FROM public.omp_session_files WHERE path IN ({names});"):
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


def ensure_unchanged(path: Path, st: os.stat_result, stored: tuple[int, int]) -> None:
    stored_ms, stored_bytes = stored
    if st.st_mtime_ns // 1_000_000 > stored_ms:
        reason = "newer than"
    elif st.st_size > stored_bytes:
        reason = "larger than"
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


def check_recent(dsn: str, cwd: Path, custom_dir: Path | None, profile: str | None) -> Path:
    dirs = [Path(os.path.abspath(custom_dir))] if custom_dir else project_dirs(cwd, session_root(profile))
    local = {
        path: path.stat()
        for directory in dirs
        for path in directory.glob("*.jsonl")
        if NAME.fullmatch(path.name) and path.is_file()
    }
    if local:
        stored = store_rows(dsn, list(local))
        for path, row in stored.items():
            ensure_unchanged(path, local[path], row)
        matches: list[str] = []
        for directory in dirs:
            start, end = quote(f"{directory}/"), quote(f"{directory}0")
            matches.append(f"(path COLLATE \"C\" >= {start} AND path COLLATE \"C\" < {end}"
                           + f" AND strpos(substr(path, {len(str(directory)) + 2}), '/') = 0)")
        newest_sql = int(sql(dsn, "SELECT coalesce(max(mtime_ms), 0) FROM public.omp_session_files WHERE "
                             + " OR ".join(matches) + ";")[0])
        newer = ((st.st_mtime_ns, path) for path, st in local.items()
                 if path not in stored and st.st_mtime_ns // 1_000_000 > newest_sql)
        if latest := max(newer, default=None):
            raise Refusal(f"unnamed resume would skip a newer file-backed session; run omp --resume {shlex.quote(str(latest[1]))}")
    return dirs[0]


class ImportStream:
    """Keep the installed importer's COPY and digest check but suppress its per-file COMMIT."""

    def __init__(self, write: Callable[[str], int]):
        self.write_to_pipe: Callable[[str], int] = write

    def write(self, text: str) -> int:
        # COPY data may itself end with those characters. Only the digest SQL block commits.
        if text.startswith("DO $$"):
            text = text.removesuffix("COMMIT;\n")
        return self.write_to_pipe(text)


def adopt(dsn: str, root: Path) -> None:
    children = sorted(p for p in root.with_suffix("").rglob("*.jsonl") if p.is_file())
    stats = {p: p.stat() for p in [*children, root]}
    stored = store_rows(dsn, list(stats), root)
    for path in stats:
        if path in stored:
            ensure_unchanged(path, stats[path], stored[path])
        elif root in stored:
            raise Refusal(f"{path} is missing from the stored session tree; reconcile it with SQL before running omp --resume again")
    if root in stored:
        return

    importer = load_importer()
    sid = importer.header_session_id(str(root))
    if sid is None or not re.fullmatch(UUID, sid):
        raise Refusal(f"{root} has no valid session ID in its header; check the transcript and run omp --resume with the original file")
    if aliases := indexed_paths(dsn, sid):
        raise Refusal(f"{root} has no SQL row, but its session id is already stored; run omp --resume with the stored path: {aliases[0]}")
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


class Arguments(argparse.Namespace):
    mode: str = ""
    target: str = ""
    session_dir: Path | None = None
    profile: str | None = None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("mode", choices=("adopt", "stored", "stored-id", "locate", "check-recent"))
    _ = parser.add_argument("target")
    _ = parser.add_argument("--session-dir", type=Path)
    _ = parser.add_argument("--profile")
    args = parser.parse_args(namespace=Arguments())
    try:
        if args.mode == "locate":
            path = find_local(args.target, args.session_dir, args.profile)
            if path:
                print(path)
            return 0
        dsn_file = os.environ.get("OMP_SESSION_SQL_DSN_FILE")
        if not dsn_file:
            raise Refusal("no session database connection file; check the host's omp-session-dsn.timer")
        dsn = Path(dsn_file).read_text().strip()
        url = urlsplit(dsn)
        if (url.scheme != "postgres" or url.hostname != "127.0.0.1" or url.port != 5432
                or not url.username or url.password is not None or url.path != "/omp_sessions"
                or url.query != "sslmode=disable" or url.fragment):
            raise Refusal(f"{dsn_file} is not the passwordless loopback session store URL; run systemctl --user start omp-session-dsn.service on the host")
        if args.mode == "check-recent":
            print(check_recent(dsn, Path(args.target), args.session_dir, args.profile))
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
                ensure_unchanged(path, path.stat(), stored)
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
