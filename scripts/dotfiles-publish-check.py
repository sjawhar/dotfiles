"""Read-only stale-file check used by dotfiles-publish."""

import os
import re
import subprocess
import sys
from collections.abc import Iterator

DIFF_OPTIONS = ("--no-ext-diff", "--no-textconv", "--diff-algorithm=myers", "--no-indent-heuristic", "--no-color")
HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+", re.MULTILINE)
BLAME = re.compile(rb"^([0-9a-f]+) \d+ \d+ \d+$", re.MULTILINE)


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args])


def resolve_commit(rev: str) -> str:
    return git("rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}").decode().strip()


def is_ancestor(older: str, newer: str) -> bool:
    result = subprocess.run(["git", "merge-base", "--is-ancestor", older, newer], check=False)
    if result.returncode != 1:
        result.check_returncode()
    return result.returncode == 0


def line_counts(old: str, new: str) -> tuple[int, int] | None:
    if old == new:
        return (0, 0)
    added, removed, _ = git("diff", *DIFF_OPTIONS, "--numstat", old, new).split(b"\t", 2)
    return None if added == b"-" else (int(added), int(removed))


def older_versions(main: str, path: str) -> Iterator[tuple[str, str]]:
    # The old blob in each path change is the version on that change's first parent.
    # That parent is the most recent main commit that had those bytes before the change.
    parent = ""
    history = git(
        "log", "--first-parent", "--full-history", "--diff-merges=first-parent",
        "--format=parent %P", "--raw", "--no-abbrev", "--no-renames", "--no-color",
        main, "--", f":(literal){path}",
    )
    for line in history.splitlines():
        if line.startswith(b"parent "):
            parent = line.removeprefix(b"parent ").partition(b" ")[0].decode()
        elif parent and line.startswith(b":100"):
            old_mode, new_mode, old_blob, new_blob, _ = line.split(maxsplit=4)
            if old_mode in (b":100644", b":100755") and (old_blob != new_blob or new_mode == b"120000"):
                yield parent, old_blob.decode()


def historical_matches(main: str, path: str, proposed: str, distance_from_main: int) -> Iterator[tuple[str, int]]:
    for rev, blob in older_versions(main, path):
        counts = line_counts(blob, proposed)
        # A small change to an old copy is still stale. Require strong evidence: less than
        # half the line edits needed from main. A one-line replacement is not a stale copy
        # just because an older version did not yet contain that line.
        if counts is not None and 2 * (distance := sum(counts)) < distance_from_main:
            yield rev, distance


def removed_line_sources(main: str, path: str, old: str, new: str) -> set[str]:
    ranges: list[str] = []
    patch = git("diff", *DIFF_OPTIONS, "--unified=0", "--inter-hunk-context=0", old, new)
    for match in HUNK.finditer(patch):
        start, count = int(match[1]), int(match[2] or b"1")
        if count:
            ranges.extend(("-L", f"{start},{start + count - 1}"))
    if not ranges:
        raise ValueError(f"Git did not report removed lines for {path!r}")
    blame = git("blame", "--first-parent", "--incremental", "--ignore-revs-file", "", *ranges, main, "--", path)
    sources = {match[1].decode() for match in BLAME.finditer(blame)}
    if not sources:
        raise ValueError(f"Git did not attribute the removed lines in {path!r}")
    return sources


def stale_paths(main: str, proposed: str) -> Iterator[tuple[str, str, bool, list[str]]]:
    raw = git("diff", "--raw", "-z", "--no-abbrev", "--no-relative", "--no-renames", "--diff-filter=M", main, proposed)
    records = iter(raw.split(b"\0")[:-1])
    for header, path_bytes in zip(records, records, strict=True):
        old_mode, new_mode, old_id, new_id, _ = header.split()
        if old_mode not in (b":100644", b":100755") or new_mode not in (b"100644", b"100755"):
            continue
        old, new, path = old_id.decode(), new_id.decode(), os.fsdecode(path_bytes)
        counts = line_counts(old, new)
        if counts is None or not counts[1]:
            continue
        closest = cutoff = ""
        best_distance = sum(counts)
        for earlier, distance in historical_matches(main, path, new, best_distance):
            # The oldest match's range includes every commit newer than any match.
            cutoff = earlier
            if distance < best_distance:
                closest, best_distance = earlier, distance
        if not cutoff:
            continue
        sources = removed_line_sources(main, path, old, new)
        later = git("rev-list", "--first-parent", f"{cutoff}..{main}").decode().splitlines()
        dropped = [rev for rev in reversed(later) if rev in sources]
        if dropped:
            yield path, closest, best_distance == 0, dropped


def check(proposed_rev: str, main_rev: str, overrides: list[str]) -> int:
    main, proposed = resolve_commit(main_rev), resolve_commit(proposed_rev)
    allowed: set[str] = set()
    for rev in overrides:
        if not re.fullmatch(r"[0-9a-fA-F]{7,64}", rev):
            raise ValueError(f"--revert requires a main commit ID, not {rev!r}")
        oid = resolve_commit(rev)
        if not is_ancestor(oid, main):
            raise ValueError(f"--revert commit {rev} is not in main's history")
        allowed.add(oid)
    if is_ancestor(proposed, main):
        return 0
    if not is_ancestor(main, proposed):
        raise ValueError(f"{proposed[:12]} is not based on main at {main[:12]}")
    if git("rev-parse", "--is-shallow-repository").strip() == b"true":
        raise ValueError("main's history is incomplete in this shallow checkout")

    missing: set[str] = set()
    for path, earlier, exact, dropped in stale_paths(main, proposed):
        uncovered = set(dropped) - allowed
        status = "stale copy" if uncovered else "deliberate revert"
        kind = "matches" if exact else "closely matches"
        commits = ", ".join(rev[:12] for rev in dropped)
        print(f"dotfiles-publish: {status}: {path!r} {kind} main at {earlier[:12]} and drops lines from {commits}.", file=sys.stderr)
        missing.update(uncovered)
    if not missing:
        return 0
    print("dotfiles-publish: Refusing to publish. Rebase the edit onto current main, then republish.", file=sys.stderr)
    missing_ids = ", ".join(rev[:12] for rev in sorted(missing))
    print(f"dotfiles-publish: Missing --revert commits: {missing_ids}.", file=sys.stderr)
    print("dotfiles-publish: For a deliberate revert, pass --revert <commit> for each commit whose lines it drops.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    try:
        candidate, base, *reverts = sys.argv[1:]
        sys.exit(check(candidate, base, reverts))
    except (OSError, subprocess.CalledProcessError, ValueError) as error:
        sys.exit(f"dotfiles-publish: could not check for stale files: {error}")
