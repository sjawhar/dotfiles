#!/usr/bin/env python3
"""devbox/gocache-cap holds each cache to the line of the go commands that can reach it, and on a nearly
full disk removes whole the caches no go command can reach that have gone idle.

At 12:00Z on 2026-12-16 sami-devbox held 510 GB in 730 Go build caches, one or more per worktree,
against a 50 GB cap. One go command 25 min old drew the line for all of them and held 52 GB back,
though a go command builds in one cache, and after every pass the caches stayed far over the cap.
Each cache's line is now drawn by the oldest running go command that can reach it: in this mount
namespace the cache cmd/go resolves from its environment, its go env file or the defaults; in an
agent box's namespace the caches its mounts show it; and every cache when that cannot be told. Past
the cap on a filesystem over the low-space mark, a cache no go command can reach, that no process of
this user holds and that has had no new entry for GOCACHE_IDLE_MIN goes whole, by a rename to a
sibling, the longest idle first.

Technique: the ps, go and df stubs and the scratch /proc of test_gocache_cap_guard. MOUNTINFO is this
process's mount table, and each stubbed process gets a mount table, a root and an environment of its
own in the scratch /proc.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from scripts.tests.test_gocache_cap_guard import BOX_UID, HOUR, MIN, SELF, Harness, go
from scripts.tests.test_gocache_cap_low_space import HALF_FULL, NEARLY_FULL, OVER_THE_CAP

# This namespace's mount table: one filesystem at /, mount id 21.
HOST_MOUNTS = "21 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n"
LONG = 2 * HOUR  # a go command running this long holds everything newer than 3 h 10 min.


class GocacheCapReach(Harness):
    def setUp(self) -> None:
        super().setUp()
        self.scratch = self.root / "scratch"
        self.lane_a = self.make_cache(self.scratch / "wt-a" / "gocache")
        self.lane_b = self.make_cache(self.scratch / "wt-b" / "gocache")
        # Not "b1": a directory named with two hex digits is an entry directory, which the search skips.
        self.box = self.make_cache(self.scratch / "box-cache" / "box1" / "go-build")
        self.home = self.root / "home"
        self.default = self.make_cache(self.home / ".cache" / "go-build")
        mounts = self.root / "mountinfo"
        mounts.write_text(HOST_MOUNTS, encoding="utf-8")
        self.env.update(GOCACHE_CAP_ROOTS=f"{self.scratch} {self.home / '.cache'}", MOUNTINFO=str(mounts))
        self.df = "".join(f"{d} {NEARLY_FULL}\n" for d in (self.scratch, self.home))

    def process(self, pid: int, mounts: str, root: str = "/", environ: dict[str, str] | None = None) -> None:
        """Give stubbed process PID a mount table, a root and, if ENVIRON is given, an environment."""
        directory = self.proc / str(pid)
        directory.mkdir(exist_ok=True)
        (directory / "mountinfo").write_text(mounts, encoding="utf-8")
        (directory / "root").symlink_to(root)
        if environ is not None:
            (directory / "environ").write_bytes(b"".join(f"{k}={v}\0".encode() for k, v in environ.items()))

    def host_go(self, pid: int, age: int, **environ: str) -> str:
        """A go command in this mount namespace whose environment this user can read."""
        self.process(pid, HOST_MOUNTS, environ=environ)
        return go(age, pid=pid)

    def box_go(self, pid: int, age: int, extra: str = "") -> str:
        """A go command in an agent box: its own root, the box's cache directory bound in, and no
        environment this user can read."""
        self.process(pid, "900 800 0:300 / / rw - overlay overlay rw,lowerdir=/x\n"
                          f"901 900 8:1 {self.box.parent} /home/ubuntu/.cache rw - ext4 /dev/sda1 rw\n"
                          "902 900 0:5 / /proc rw - proc proc rw\n" + extra)
        return go(age, pid=pid, uid=BOX_UID)

    def leftovers(self) -> list[Path]:
        return sorted(self.scratch.rglob("*.removing.*"))

    def test_a_go_command_holds_back_only_the_cache_it_builds_in(self) -> None:
        # Under the low-space mark: the 120-min floor, and a 2-hour-old command's line 3 h 10 min back.
        built = self.entry("old-d", 130 * MIN, cache=self.lane_a)
        other = self.entry("old-d", 130 * MIN, size=37, cache=self.lane_b)
        r = self.run_cap(SELF + self.host_go(4242, LONG, GOCACHE=str(self.lane_a)),
                         STUB_DF_TABLE=f"{self.scratch} {HALF_FULL}\n{self.home} {HALF_FULL}\n", **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(built.exists(), r.stdout)
        self.assertFalse(other.exists(), r.stdout)
        self.assertIn("the oldest running go command (pid 4242, 7200s old) kept everything newer than ", r.stdout)
        self.assertIn(" in the one cache it can reach", r.stdout)
        self.assertIn("gocache-cap: reclaimed-bytes: 37\n", r.stdout)

    def test_an_idle_worktree_cache_goes_whole_while_another_worktree_builds(self) -> None:
        building = self.entry("held-d", 100 * MIN, cache=self.lane_a)
        _ = self.entry("old-d", 100 * MIN, size=11, cache=self.lane_b)
        _ = self.entry("idle-d", 45 * MIN, size=1000, cache=self.lane_b)
        fresh = self.entry("fresh-d", 20 * MIN, cache=self.box)
        r = self.run_cap(SELF + self.host_go(4242, LONG, GOCACHE=str(self.lane_a)), STUB_DF_TABLE=self.df,
                         **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(building.exists(), r.stdout)
        self.assertFalse(self.lane_b.exists(), r.stdout)
        self.assertTrue(fresh.exists(), r.stdout)
        self.assertEqual(self.leftovers(), [])
        self.assertIn("gocache-cap: removed 1 whole cache over the low-space mark that no running go command can "
                      "reach and that had no new entry for 30 min, the longest idle first, 1000 bytes", r.stdout)
        self.assertIn("gocache-cap: reclaimed-bytes: 1011\n", r.stdout)

    @staticmethod
    def settle(*paths: Path) -> None:
        """Date PATHS 3 hours back, before the 2-hour-old go command started: it reads its env files as it
        starts, so one changed since then cannot say what it read."""
        then = time.time() - 3 * HOUR
        for path in paths:
            os.utime(path, (then, then))

    def env_file(self, path: Path, text: str) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(text, encoding="utf-8")
        self.settle(path, path.parent)
        return path

    def toolchain(self, go_env: str) -> Path:
        """A toolchain directory with bin/go and a go.env, dated before the go command started."""
        sdk = self.root / "sdk"
        (sdk / "bin").mkdir(parents=True)
        (sdk / "bin" / "go").touch()
        _ = self.env_file(sdk / "go.env", go_env)
        return sdk

    def resolves_to(self, case: str) -> tuple[dict[str, str], Path]:
        """A go command's environment for one way cmd/go finds its cache, and the cache it finds."""
        if case == "GOCACHE":
            return {"GOCACHE": str(self.lane_b)}, self.lane_b
        if case == "a symlink":
            link = self.root / "link-to-cache"
            link.symlink_to(self.lane_b)
            return {"GOCACHE": str(link)}, self.lane_b
        if case == "the go env file":
            _ = self.env_file(self.home / ".config" / "go" / "env", f"GOPRIVATE=x\nGOCACHE=/stale\nGOCACHE={self.lane_b}\n")
            return {"HOME": str(self.home)}, self.lane_b
        if case == "GOENV":
            path = self.env_file(self.root / "goenv" / "env", f"GOCACHE={self.lane_b}\n")
            return {"GOENV": str(path), "HOME": "/nowhere"}, self.lane_b
        if case == "the toolchain's go.env":
            sdk = self.toolchain(f"GOCACHE={self.lane_b}\nGOCACHE=/second\n")
            (self.proc / "4242").mkdir()
            (self.proc / "4242" / "exe").symlink_to(sdk / "bin" / "go")
            return {"GOENV": "off", "HOME": str(self.home)}, self.lane_b
        if case == "GOROOT in the go env file":
            sdk = self.toolchain(f"GOCACHE={self.lane_b}\n")
            _ = self.env_file(self.home / ".config" / "go" / "env", f"GOROOT={sdk}\n")
            return {"HOME": str(self.home)}, self.lane_b
        if case == "an empty GOCACHE line in the go env file":
            # cmd/go reads the user's env file first, and the toolchain's go.env sets nothing it set.
            sdk = self.toolchain(f"GOCACHE={self.lane_a}\n")
            _ = self.env_file(self.home / ".config" / "go" / "env", f"GOROOT={sdk}\nGOCACHE=\n")
            return {"HOME": str(self.home)}, self.default
        self.settle(self.home)  # no env file: the directory it would be in has not changed either
        if case == "XDG_CACHE_HOME":
            return ({"XDG_CACHE_HOME": str(self.lane_b.parent), "HOME": str(self.home)},
                    self.make_cache(self.lane_b.parent / "go-build"))
        return {"HOME": str(self.home)}, self.default

    def test_the_cache_a_running_go_command_resolves_to_is_kept(self) -> None:
        for case in ("GOCACHE", "a symlink", "the go env file", "GOENV", "the toolchain's go.env",
                     "GOROOT in the go env file", "an empty GOCACHE line in the go env file", "XDG_CACHE_HOME",
                     "Go's default"):
            with self.subTest(case=case):
                environ, kept = self.resolves_to(case)
                held = self.entry("held-d", 100 * MIN, cache=kept)
                idle = self.entry("idle-d", 45 * MIN, cache=kept)
                _ = self.entry("idle-d", 45 * MIN, cache=self.lane_a)
                r = self.run_cap(SELF + self.host_go(4242, LONG, **environ), STUB_DF_TABLE=self.df, **OVER_THE_CAP)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertTrue(held.exists() and idle.exists(), r.stdout)
                self.assertFalse(self.lane_a.exists(), r.stdout)
                self.tearDown()
                self.setUp()

    def test_a_go_command_in_an_agent_box_holds_only_the_caches_its_mounts_show_it(self) -> None:
        # Its environment cannot be read, and its paths are its own anyway: the box's cache directory
        # is bound in, so that cache keeps the box command's line; the worktree caches do not.
        boxed = self.entry("held-d", 100 * MIN, cache=self.box)
        _ = self.entry("idle-d", 45 * MIN, cache=self.box)
        lane = self.entry("old-d", 100 * MIN, cache=self.lane_b)
        _ = self.entry("idle-d", 45 * MIN, cache=self.lane_b)
        r = self.run_cap(SELF + self.box_go(777, LONG), STUB_DF_TABLE=self.df, **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(boxed.exists(), r.stdout)
        self.assertFalse(lane.exists(), r.stdout)
        self.assertFalse(self.lane_b.exists(), r.stdout)
        self.assertTrue(self.box.exists(), r.stdout)

    def test_a_go_env_file_changed_since_the_command_started_says_nothing_of_its_cache(self) -> None:
        # The command read the file as it started, two hours ago; what it says now may not be what it read.
        _ = (self.home / ".config" / "go").mkdir(parents=True)
        _ = (self.home / ".config" / "go" / "env").write_text(f"GOCACHE={self.lane_b}\n", encoding="utf-8")
        held = self.entry("held-d", 100 * MIN, cache=self.lane_a)
        _ = self.entry("idle-d", 45 * MIN, cache=self.lane_a)
        r = self.run_cap(SELF + self.host_go(4242, LONG, HOME=str(self.home)), STUB_DF_TABLE=self.df,
                         **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(held.exists(), r.stdout)
        self.assertTrue(self.lane_a.exists(), r.stdout)
        self.assertIn("a running go command whose caches cannot be told (pid 4242)", r.stdout)

    def test_a_mount_table_longer_than_one_environment_string_is_read_whole(self) -> None:
        # Linux takes at most 128 KiB in one argument or environment string.
        many = "".join(f"{1000 + i} 900 0:{2000 + i} / /m/{i:04d} rw,nosuid,nodev - tmpfs tmpfs rw,size=65536k\n"
                       for i in range(3000))
        self.assertGreater(len(many), 128 * 1024)
        boxed = self.entry("held-d", 100 * MIN, cache=self.box)
        _ = self.entry("idle-d", 45 * MIN, cache=self.lane_b)
        r = self.run_cap(SELF + self.box_go(777, LONG, extra=many), STUB_DF_TABLE=self.df, **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(boxed.exists(), r.stdout)
        self.assertFalse(self.lane_b.exists(), r.stdout)

    def test_an_idle_cache_something_holds_is_passed_over_for_the_next(self) -> None:
        older = self.entry("idle-d", 50 * MIN, size=1000000, cache=self.lane_a)
        newer = self.entry("idle-d", 40 * MIN, size=1000000, cache=self.lane_b)
        (self.proc / "5555").mkdir()
        (self.proc / "5555" / "cwd").symlink_to(self.lane_a)
        r = self.run_cap(SELF, STUB_DF_TABLE=self.df, GOCACHE_TRIM_BYTES="0", GOCACHE_CAP_BYTES="1500000")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(older.exists(), r.stdout)
        self.assertFalse(newer.exists(), r.stdout)
        self.assertIn("removed 1 whole cache over", r.stdout)

    def test_a_removal_that_cannot_finish_leaves_a_cache_the_next_run_finds(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root removes a file in a directory it may not write")
        _ = self.entry("idle-d", 45 * MIN, cache=self.lane_b)
        stuck = self.lane_b / "ab" / "stuck"
        stuck.mkdir()
        (stuck / "x").touch()
        stuck.chmod(0o555)
        self.addCleanup(lambda: [p.chmod(0o755) for p in self.scratch.rglob("stuck")])
        r = self.run_cap(SELF, STUB_DF_TABLE=self.df, **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        [sibling] = self.leftovers()
        self.assertTrue((sibling / "trim.txt").exists() and (sibling / "README").exists(), r.stdout)
        self.assertIn(f"gocache-cap: could not remove all of {sibling}; a later run tries again", r.stderr)
        (sibling / "ab" / "stuck").chmod(0o755)
        r = self.run_cap(SELF, STUB_DF_TABLE=self.df, **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.leftovers(), [], r.stdout + r.stderr)

    def untold(self, case: str) -> str:
        """The ps row of a 2-hour-old go command whose caches cannot be told, set up in the scratch /proc."""
        if case == "this namespace, environment unreadable":
            self.process(4242, HOST_MOUNTS)
        elif case == "another root":
            self.process(4242, HOST_MOUNTS, root=str(self.root), environ={"GOCACHE": str(self.lane_a)})
        elif case == "a box with a filesystem this namespace lacks":
            return self.box_go(4242, LONG, extra="903 900 0:77 / /work rw - nfs4 server:/export rw\n")
        elif case == "a relative GOCACHE":
            return self.host_go(4242, LONG, GOCACHE="gocache")
        return go(LONG)

    def test_a_go_command_whose_caches_cannot_be_told_holds_every_cache(self) -> None:
        for case in ("this namespace, environment unreadable", "another root", "no mount table",
                     "a box with a filesystem this namespace lacks", "a relative GOCACHE"):
            with self.subTest(case=case):
                held = self.entry("held-d", 100 * MIN, cache=self.lane_b)
                _ = self.entry("idle-d", 45 * MIN, cache=self.lane_b)
                r = self.run_cap(SELF + self.untold(case), STUB_DF_TABLE=self.df, **OVER_THE_CAP)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertTrue(held.exists(), r.stdout)
                self.assertIn("gocache-cap: a running go command whose caches cannot be told (pid 4242) may use any "
                              "of them, so no whole cache goes\n", r.stdout)
                self.tearDown()
                self.setUp()

    def test_a_cache_a_process_holds_a_path_in_stays(self) -> None:
        # devbox/proc-holds.sh's rule: here a process's working directory is inside the cache.
        _ = self.entry("idle-d", 45 * MIN, cache=self.lane_a)
        _ = self.entry("idle-d", 45 * MIN, cache=self.lane_b)
        (self.proc / "5555").mkdir()
        (self.proc / "5555" / "cwd").symlink_to(self.lane_b / "ab")
        r = self.run_cap(SELF, STUB_DF_TABLE=self.df, **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.lane_a.exists(), r.stdout)
        self.assertTrue(self.lane_b.exists(), r.stdout)
        self.assertIn("removed 1 whole cache over", r.stdout)
        self.assertIn("kept 1 a process holds", r.stdout)

    def test_a_cache_with_a_new_entry_inside_the_idle_time_stays(self) -> None:
        recent = self.entry("recent-d", 20 * MIN, cache=self.lane_b)
        r = self.run_cap(SELF, STUB_DF_TABLE=self.df, **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(recent.exists(), r.stdout)
        self.assertIn("has gone 30 min without a new entry, so no whole cache goes", r.stdout)

    def test_under_the_low_space_mark_no_cache_goes_whole(self) -> None:
        idle = self.entry("idle-d", 45 * MIN, cache=self.lane_b)
        r = self.run_cap(SELF, STUB_DF_TABLE=f"{self.scratch} {HALF_FULL}\n{self.home} {HALF_FULL}\n",
                         **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(idle.exists(), r.stdout)
        self.assertNotIn("whole cache", r.stdout)

    def test_a_cache_with_another_inside_does_not_go_whole(self) -> None:
        inner = self.make_cache(self.lane_b / "INFRA")
        outer = self.entry("idle-d", 45 * MIN, cache=self.lane_b)
        _ = self.entry("idle-d", 45 * MIN, cache=inner)
        r = self.run_cap(SELF, STUB_DF_TABLE=self.df, **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(outer.exists(), r.stdout)
        self.assertFalse(inner.exists(), r.stdout)

    def test_the_longest_idle_cache_goes_first_and_only_what_the_cap_needs(self) -> None:
        older = self.entry("idle-d", 50 * MIN, size=1000000, cache=self.lane_a)
        newer = self.entry("idle-d", 40 * MIN, size=1000000, cache=self.lane_b)
        r = self.run_cap(SELF, STUB_DF_TABLE=self.df, GOCACHE_TRIM_BYTES="0", GOCACHE_CAP_BYTES="1500000")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(older.exists(), r.stdout)
        self.assertTrue(newer.exists(), r.stdout)
        self.assertNotIn("still over the cap", r.stdout)

    def test_an_idle_time_that_is_not_a_number_is_refused(self) -> None:
        idle = self.entry("idle-d", 45 * MIN, cache=self.lane_b)
        for value in ("thirty", "-5", "1234567"):
            r = self.run_cap(SELF, STUB_DF_TABLE=self.df, GOCACHE_IDLE_MIN=value, **OVER_THE_CAP)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("GOCACHE_IDLE_MIN must be a whole number of minutes", r.stderr)
            self.assertTrue(idle.exists(), r.stdout)
