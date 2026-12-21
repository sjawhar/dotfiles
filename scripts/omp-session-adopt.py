#!/usr/bin/env python3
"""Import one file-backed omp session before its first SQL resume; never replace a row."""

import argparse
import importlib.machinery
import importlib.util
import json
import os
import re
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
    import_one: Callable[[str, str, int, int], tuple[bool, str | None, str, int]]


UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
NAME = re.compile(rf"^.+_({UUID})\.jsonl$")


def session_root(profile_flag: str | None) -> Path:
    home = Path.home()
    override = Path(os.path.expanduser(os.environ.get("OMP_CONFIG_ROOT", "")))
    root = override if override.is_absolute() else home / (os.environ.get("PI_CONFIG_DIR") or ".omp")
    profile = (profile_flag if profile_flag is not None
               else os.environ.get("OMP_PROFILE", os.environ.get("PI_PROFILE", ""))).strip()
    agent = os.environ.get("PI_CODING_AGENT_DIR", "")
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
    return result.stdout.splitlines()


def indexed_paths(dsn: str, sid: str) -> list[Path]:
    return [
        Path(cast(str, json.loads(line)))
        for line in sql(dsn, "SELECT to_json(f.path) FROM public.omp_session_files_ids i "
                        + "JOIN public.omp_session_files f USING (path) "
                        + f"WHERE i.session_id = {quote(sid)};")
    ]


def mtimes(dsn: str, paths: list[Path]) -> dict[Path, int]:
    names = ",".join(quote(str(path)) for path in paths)
    result: dict[Path, int] = {}
    for line in sql(dsn, "SELECT json_build_array(path, mtime_ms) FROM public.omp_session_files "
                        + f"WHERE path IN ({names});"):
        path, mtime = cast(tuple[str, int], json.loads(line))
        result[Path(path)] = mtime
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


def ensure_unchanged(path: Path, st: os.stat_result, stored_ms: int) -> None:
    if st.st_mtime_ns // 1_000_000 > stored_ms:
        raise Refusal(f"{path} is newer than its SQL row; run omp --resume with the SQL transcript only after reconciling the local file and the stored conversation")


def adopt(dsn: str, root: Path) -> None:
    st = root.stat()
    stored = mtimes(dsn, [root]).get(root)
    if stored is not None:
        ensure_unchanged(root, st, stored)
        return
    match = NAME.fullmatch(root.name)
    if match and (aliases := indexed_paths(dsn, match[1])):
        raise Refusal(f"{root} has no SQL row, but its session id is already stored; run omp --resume with the stored path: {aliases[0]}")

    importer = load_importer()
    tree = root.with_suffix("")
    children = sorted(p for p in tree.rglob("*.jsonl") if p.is_file())
    old = mtimes(dsn, children) if children else {}
    stats = {path: path.stat() for path in children}
    for path, modified in old.items():
        ensure_unchanged(path, stats[path], modified)
    # Root last: a partial import is retried by the next resume, which skips the children already saved.
    stats[root] = st
    begin = importer.PINNED_BEGIN
    for path, before in stats.items():
        if path in old:
            continue
        if path.stat() != before or not stat.S_ISREG(before.st_mode) or before.st_size == 0:
            raise Refusal(f"{path} is empty or changed during adoption; close its writer and run omp --resume again")
        mtime = before.st_mtime_ns // 1_000_000
        # The sweep's importer normally replaces rows. Reserve this path in its own transaction
        # before either DELETE: the primary key rejects a concurrent writer's row and psql stops.
        importer.PINNED_BEGIN = begin + (
            "INSERT INTO public.omp_session_files (path, content, mtime_ms, byte_len) "
            + f"VALUES ({quote(str(path))}, '', {mtime}, 0);\n"
        )
        if path == root and match:
            # omp does not add its id index entry when opening an existing row by path.
            # Commit both together so later resumes and moves can use the id alone.
            importer.PINNED_BEGIN += (
                "INSERT INTO public.omp_session_files_ids (path, session_id) "
                + f"VALUES ({quote(str(path))}, {quote(match[1])}) "
                + "ON CONFLICT (path) DO UPDATE SET session_id = excluded.session_id;\n"
            )
        ok, digest, _, _ = importer.import_one(dsn, str(path), before.st_size, mtime)
        if not ok or not digest:
            raise Refusal(f"could not import and verify {path}; check the session store and close any other writer, then run omp --resume again")

class Arguments(argparse.Namespace):
    mode: str = ""
    target: str = ""
    session_dir: Path | None = None
    profile: str | None = None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("mode", choices=("adopt", "stored", "stored-id", "locate"))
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
        if args.mode == "stored-id":
            paths = indexed_paths(dsn, args.target)
            if len(paths) != 1:
                return 1
            print(paths[0])
            return 0
        if args.mode == "stored":
            path = Path(args.target)
            stored = mtimes(dsn, [path]).get(path)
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
