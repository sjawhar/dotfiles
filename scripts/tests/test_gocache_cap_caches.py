#!/usr/bin/env python3
"""devbox/gocache-cap caps every Go build cache under its roots, and their sum, not each one.

On 2026-11-21 at 03:2xZ sami-devbox held 475 GB in ~/.cache/go-build, Go's default for a go command
with no GOCACHE (omp's Python eval kernel drops GOCACHE from the environment it gives its tools),
and lane caches named with GOCACHE=<a directory of the lane's own> under /mnt/scratch/<user>, at any
depth. gocache-cap capped one directory, the box's GOCACHE, so none of them was capped.

Technique: the ps, go and df stubs and the scratch /proc of test_gocache_cap_guard; the roots are a
scratch tree's, set through GOCACHE_CAP_ROOTS, with caches made where the lanes and Go put them.
"""

import re
import shutil
import subprocess
import unittest
from pathlib import Path

from scripts.tests.test_gocache_cap_guard import HOUR, NO_AGES, SELF, UID, Harness, go

# A du that removes STUB_DU_REMOVE (space-separated paths) on its STUB_DU_REMOVE_AT-th call, then runs
# the real du, as a reaper that removes a session's cache while gocache-cap measures it would.
DU_REMOVING_STUB = r"""#!/bin/bash
n=$(($(cat "$STUB_DU_CALLS" 2>/dev/null || echo 0) + 1))
echo "$n" >"$STUB_DU_CALLS"
if [[ "$n" == "${STUB_DU_REMOVE_AT:-0}" ]]; then
    read -ra gone <<<"$STUB_DU_REMOVE"
    rm -rf "${gone[@]}"
fi
exec REAL_DU "$@"
"""

# GNU `du -sbx -- PATH...` on a scratch tree whose filesystems the test chooses: each PATH's size is
# its row of STUB_DU_TABLE ("<path> <bytes>" per line), the bytes du -x reads on PATH's own
# filesystem, so a parent's row leaves out a cache mounted inside it.
DU_MOUNTS_STUB = r"""#!/bin/bash
while (($#)) && [[ "$1" != -- ]]; do shift; done
shift
for operand in "$@"; do
    size=0
    while read -r path bytes; do
        if [[ "$path" == "$operand" ]]; then size="$bytes"; fi
    done <<<"$STUB_DU_TABLE"
    printf '%s\t%s\n' "$size" "$operand"
done
"""


def sizes(stdout: str) -> tuple[int, int, int]:
    """The bytes gocache-cap says the caches held, held at the end, and it deleted."""
    held = re.search(r" held (\d+) bytes", stdout)
    now = re.search(r"; now (\d+) bytes", stdout)
    removed = re.search(r"gocache-cap: reclaimed-bytes: (\d+)\n", stdout)
    assert held and now and removed, stdout
    return int(held.group(1)), int(now.group(1)), int(removed.group(1))


class GocacheCapCaches(Harness):
    def setUp(self) -> None:
        super().setUp()
        self.scratch = self.root / "scratch"
        self.home_cache = self.root / ".cache"
        self.scratch.mkdir()
        self.home_cache.mkdir()
        self.env["GOCACHE_CAP_ROOTS"] = f"{self.scratch} {self.home_cache}"

    def du_removing(self, *paths: Path, at: int) -> dict[str, str]:
        """Put the removing du first on PATH; the settings that make it remove PATHS on call AT."""
        real = shutil.which("du")
        assert real is not None
        stub = self.root / "bin" / "du"
        stub.write_text(DU_REMOVING_STUB.replace("REAL_DU", real), encoding="utf-8")
        stub.chmod(0o755)
        return {"STUB_DU_CALLS": str(self.root / "du-calls"), "STUB_DU_REMOVE_AT": str(at),
                "STUB_DU_REMOVE": " ".join(str(p) for p in paths)}

    def test_a_cache_inside_another_on_its_own_filesystem_is_measured(self) -> None:
        # The lane's cache is a mount inside the box's GOCACHE: du -x on the parent stops at it, so
        # measured over the parent alone the caches read 100 bytes, under the trim size, and its
        # 1,000-byte old entry would never go.
        parent = self.make_cache(self.scratch / "gocache")
        lane = self.make_cache(parent / "INFRA")
        old = self.entry("old-d", 4 * HOUR, size=1000, cache=lane)
        stub = self.root / "bin" / "du"
        stub.write_text(DU_MOUNTS_STUB, encoding="utf-8")
        stub.chmod(0o755)
        r = self.run_cap(STUB_DU_TABLE=f"{parent} 100\n{lane} 1000\n", GOCACHE_TRIM_BYTES="500",
                         GOCACHE_CAP_BYTES="1000000000")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"gocache-cap: 2 Go build caches under {self.scratch} {self.home_cache} (to depth 4) held 1100 "
                      "bytes, over the trim size of 500; deleted 1000 bytes of entries unused for 180 min", r.stdout)
        self.assertFalse(old.exists(), r.stdout)

    def test_a_cache_inside_another_and_one_reached_by_a_symlink_count_once(self) -> None:
        # The lane's go command names its cache through a symlink: the same directory as the lane
        # cache the search finds inside the box's GOCACHE. Each file counts once, so what the caches
        # held, less what was deleted, is what they hold after.
        parent = self.make_cache(self.scratch / "gocache")
        lane = self.make_cache(parent / "INFRA")
        link = self.root / "lane-link"
        link.symlink_to(lane)
        old = [self.entry("old-d", 4 * HOUR, size=5000, cache=parent),
               self.entry("old-d", 4 * HOUR, size=7000, cache=lane)]
        kept = self.entry("new-d", 0, size=3000, cache=lane)
        self.environ(4242, GOCACHE=str(link))
        before = int(subprocess.run(["du", "-sb", str(parent)], capture_output=True, text=True, check=True)
                     .stdout.split()[0])
        r = self.run_cap(SELF + go(60, pid=4242), GOCACHE_TRIM_BYTES="0", GOCACHE_CAP_BYTES="1000000000")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"gocache-cap: 2 Go build caches under {self.scratch} {self.home_cache} (to depth 4) held "
                      f"{before} bytes", r.stdout)
        self.assertNotIn("more a running go command builds in", r.stdout)
        self.assertEqual([p for p in old if p.exists()], [], r.stdout)
        self.assertTrue(kept.exists(), r.stdout)
        held, now, removed = sizes(r.stdout)
        self.assertEqual(removed, 12000, r.stdout)
        self.assertEqual(held - removed, now, r.stdout)

    def test_caches_gone_before_du_measures_them_hold_nothing(self) -> None:
        # A session's cache, removed by session-scratch-reap while gocache-cap runs beside it.
        cache = self.make_cache(self.scratch / "session-tmp" / "123-AbCd" / "gocache")
        self.entry("old-d", 4 * HOUR, cache=cache)
        r = self.run_cap(**self.du_removing(cache, at=1), **NO_AGES)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"gocache-cap: 1 Go build cache under {self.scratch} {self.home_cache} (to depth 4) holds 0 "
                      "bytes, at or under the trim size of 0", r.stdout)
        self.assertIn("gocache-cap: reclaimed-bytes: 0\n", r.stdout)

    def test_caches_gone_between_its_passes_hold_nothing_after(self) -> None:
        # Measured once, trimmed, then removed before the second du: what the trim deleted still counts.
        cache = self.make_cache(self.scratch / "session-tmp" / "123-AbCd" / "gocache")
        self.entry("old-d", 4 * HOUR, size=31, cache=cache)
        r = self.run_cap(**self.du_removing(cache, at=2), GOCACHE_TRIM_BYTES="0", GOCACHE_CAP_BYTES="1000000000")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("deleted 31 bytes of entries unused for 180 min", r.stdout)
        self.assertIn("; now 0 bytes\n", r.stdout)
        self.assertIn("gocache-cap: reclaimed-bytes: 31\n", r.stdout)

    def test_caps_every_go_build_cache_under_the_roots(self) -> None:
        caches = [
            self.make_cache(self.scratch / "gocache"),  # the box's GOCACHE
            self.make_cache(self.scratch / "lane.Ab12Cd" / "gocache"),
            self.make_cache(self.scratch / "proto-stacks" / "w1" / "gocache"),
            self.make_cache(self.scratch / "box-cache" / "agentbox-6ace86fd7cf0" / "go-build"),
            self.make_cache(self.home_cache / "go-build"),  # Go's default
        ]
        old = [self.entry("old-d", 4 * HOUR, size=10, cache=cache) for cache in caches]
        r = self.run_cap(**NO_AGES)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([p for p in old if p.exists()], [], r.stdout)
        self.assertIn("5 Go build caches under", r.stdout)
        self.assertIn("gocache-cap: reclaimed-bytes: 50\n", r.stdout)
        for cache in caches:
            self.assertTrue((cache / "trim.txt").exists(), cache)
        self.assert_go_never_ran()

    def test_a_deeper_cache_a_running_go_command_builds_in_is_capped(self) -> None:
        # Four directories down, which every pass's search does not reach, and one outside the roots.
        deep = self.make_cache(self.scratch / "session-tmp" / "123-AbCd" / "tmp.Xy" / "gocache")
        outside = self.make_cache(self.root / "elsewhere" / "gocache")
        old = [self.entry("old-d", 4 * HOUR, cache=cache) for cache in (deep, outside)]
        self.environ(4242, HOME="/home/x", GOCACHE=f"{deep}/")
        self.environ(4343, GOCACHE=str(outside))
        r = self.run_cap(SELF + go(60, pid=4242) + go(60, pid=4343), **NO_AGES)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("and 2 more a running go command builds in", r.stdout)
        self.assertEqual([p for p in old if p.exists()], [], r.stdout)

    def test_a_cache_only_a_go_toolchain_names_is_capped(self) -> None:
        # Outside the roots, named only by a process the guard counts as a go command: by its name
        # (go1.27.3-acme), or by its executable's (a process named golang running go1.27.3).
        for comm, exe in (("go1.27.3-acme", None), ("golang", "go1.27.3")):
            with self.subTest(comm=comm, exe=exe):
                outside = self.make_cache(self.root / "elsewhere" / "gocache")
                old = self.entry("old-d", 4 * HOUR, cache=outside)
                self.environ(4343, GOCACHE=str(outside))
                if exe is not None:
                    (self.proc / "4343" / "exe").symlink_to(self.root / "sdk" / exe)
                r = self.run_cap(f"{SELF}60 4343 {UID} Sl {comm}\n", **NO_AGES)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn("and 1 more a running go command builds in", r.stdout)
                self.assertFalse(old.exists(), r.stdout)
                self.tearDown()
                self.setUp()

    def test_a_deeper_cache_is_capped_by_the_search_without_a_limit(self) -> None:
        # Four directories down: every pass leaves it, a sweep by hand at every depth caps it.
        deep = self.make_cache(self.scratch / "session-tmp" / "123-AbCd" / "tmp.Xy" / "gocache")
        old = self.entry("old-d", 4 * HOUR, cache=deep)
        r = self.run_cap(**NO_AGES)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("found no Go build cache under", r.stdout)
        self.assertTrue(old.exists(), r.stdout)
        r = self.run_cap(GOCACHE_CAP_DEPTH="0", **NO_AGES)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("(at every depth)", r.stdout)
        self.assertFalse(old.exists(), r.stdout)

    def test_the_limits_hold_for_the_sum_of_the_caches(self) -> None:
        # Each cache is under the trim size; together they are over it.
        first = self.make_cache(self.scratch / "a" / "gocache")
        second = self.make_cache(self.home_cache / "go-build")
        cold = [self.entry("cold-d", 4 * HOUR, size=1000, cache=cache) for cache in (first, second)]
        sizes = [int(subprocess.run(["du", "-sb", str(c)], capture_output=True, text=True, check=True)
                     .stdout.split()[0]) for c in (first, second)]
        r = self.run_cap(GOCACHE_TRIM_BYTES=str(max(sizes) + 1), GOCACHE_CAP_BYTES="1000000000")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([p for p in cold if p.exists()], [], r.stdout)

    def test_a_cache_inside_another_is_counted_once(self) -> None:
        parent = self.make_cache(self.scratch / "gocache")
        lane = self.make_cache(parent / "INFRA")
        self.entry("a-d", 0, size=5000, cache=parent)
        self.entry("b-d", 0, size=7000, cache=lane)
        size = subprocess.run(["du", "-sb", str(parent)], capture_output=True, text=True, check=True).stdout.split()[0]
        r = self.run_cap(GOCACHE_TRIM_BYTES="1000000000")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"2 Go build caches under {self.scratch} {self.home_cache} (to depth 4) hold {size} bytes",
                      r.stdout)

    def test_a_directory_named_like_an_entry_directory_is_not_searched(self) -> None:
        # A cache keeps its entries in 00-ff; walking them costs a pass over every entry.
        self.make_cache(self.scratch / "gocache")
        hidden = self.make_cache(self.scratch / "ab" / "gocache")
        old = self.entry("old-d", 4 * HOUR, cache=hidden)
        r = self.run_cap(**NO_AGES)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("1 Go build cache under", r.stdout)
        self.assertTrue(old.exists(), r.stdout)

    def test_leaves_a_cache_go_did_not_make_alone(self) -> None:
        # golangci-lint's cache has Go's layout and its own README; its readers are not go commands.
        lint = self.make_cache(self.home_cache / "golangci-lint")
        (lint / "README").write_text("This directory holds cached build artifacts from golangci-lint.\n",
                                     encoding="utf-8")
        old = self.entry("old-d", 4 * HOUR, cache=lint)
        r = self.run_cap(**NO_AGES)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("found no Go build cache under", r.stdout)
        self.assertTrue(old.exists(), r.stdout)

    def test_says_when_it_found_no_cache(self) -> None:
        r = self.run_cap(**NO_AGES)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("found no Go build cache under", r.stdout)
        self.assertIn("gocache-cap: reclaimed-bytes: 0\n", r.stdout)

    def test_says_how_many_directories_it_could_not_read(self) -> None:
        cache = self.make_cache(self.scratch / "gocache")
        old = self.entry("old-d", 4 * HOUR, cache=cache)
        locked = self.scratch / "locked"
        self.make_cache(locked / "gocache")
        locked.chmod(0)
        try:
            r = self.run_cap(**NO_AGES)
        finally:
            locked.chmod(0o755)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"gocache-cap: 1 directory under {self.scratch} {self.home_cache} could not be read, so a Go "
                      "build cache inside one is not capped\n", r.stdout)
        self.assertIn(f"gocache-cap: 1 Go build cache under {self.scratch} {self.home_cache} (to depth 4) held",
                      r.stdout)
        self.assertFalse(old.exists(), r.stdout)


if __name__ == "__main__":
    unittest.main()
