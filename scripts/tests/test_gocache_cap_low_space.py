#!/usr/bin/env python3
"""devbox/gocache-cap, past its cap on a nearly full disk, deletes every entry no running build may hold.

On 2026-12-16 /mnt/scratch on sami-devbox, a disk of about 20 TB, fell from 990 to 416 GiB free
overnight. The shared Go build cache on it held 392 GiB at 04:14Z, and the night's builds kept about
330 GiB of it used within 2 hours, so the pass past the 50 GB cap, which deleted only entries unused
for 2 h, deleted 25.5 GB at 03:23Z and 17.7 GB at 03:37Z and never reached the cap. On a filesystem
more than GOCACHE_LOW_USED_PCT used (90 by default) that pass now deletes every entry behind the line
the running go commands draw, which is never less than 70 min back: an entry a build uses now can
carry an mtime up to an hour old.

Technique: the ps, go and df stubs and the scratch /proc of test_gocache_cap_guard; STUB_DF_TABLE
says how full each cache's filesystem is.
"""

import unittest
from pathlib import Path

from scripts.tests.test_gocache_cap_guard import MIN, SELF, Harness, go

GIB = 1024**3
TOTAL = 20 * 10**12
# /mnt/scratch on sami-devbox on 2026-12-16: 416 GiB free of about 20 TB, 97.7% used.
NEARLY_FULL = f"{TOTAL - 416 * GIB} {416 * GIB} /mnt/scratch"
HALF_FULL = f"{TOTAL // 2} {TOTAL // 2} /mnt/scratch"
# Past both size limits, with the default ages: 180 min past the first, 120 min past the second.
OVER_THE_CAP = {"GOCACHE_TRIM_BYTES": "0", "GOCACHE_CAP_BYTES": "0"}


class GocacheCapLowSpace(Harness):
    def disk(self, row: str, directory: Path | None = None) -> str:
        """A STUB_DF_TABLE row: DIRECTORY (the harness's cache by default) is on the filesystem ROW gives."""
        return f"{directory or self.cache} {row}\n"

    def test_past_the_cap_on_a_nearly_full_disk_deletes_what_no_running_build_may_hold(self) -> None:
        # A go command running for 10 min draws the line 80 min back: its 10 min, Go's hour, the margin.
        cool = self.entry("cool-d", 100 * MIN, size=17)
        held = self.entry("held-d", 75 * MIN)
        recent = self.entry("recent-d", 45 * MIN)
        r = self.run_cap(SELF + go(10 * MIN), STUB_DF_TABLE=self.disk(NEARLY_FULL), **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(cool.exists(), r.stdout)
        self.assertTrue(held.exists(), r.stdout)
        self.assertTrue(recent.exists(), r.stdout)
        self.assertIn("gocache-cap: /mnt/scratch 97.7% used, over the low-space mark of 90% used: past the cap the "
                      "caches there lose every entry unused for 80 min, the most the running go commands allow, not "
                      "only those unused for 120 min\n", r.stdout)
        self.assertIn("and in the caches over the low-space mark every entry unused for 80 min, 17 bytes in all "
                      "(the oldest running go command (pid 4242, 600s old)", r.stdout)
        self.assertIn("gocache-cap: reclaimed-bytes: 17\n", r.stdout)
        self.assert_go_never_ran()

    def test_past_the_cap_under_the_low_space_mark_keeps_the_cap_age(self) -> None:
        cool = self.entry("cool-d", 100 * MIN)
        held = self.entry("held-d", 75 * MIN)
        recent = self.entry("recent-d", 45 * MIN)
        r = self.run_cap(SELF + go(10 * MIN), STUB_DF_TABLE=self.disk(HALF_FULL), **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([p for p in (cool, held, recent) if not p.exists()], [], r.stdout)
        self.assertIn("gocache-cap: /mnt/scratch 50.0% used, at or under the low-space mark of 90% used: past the cap "
                      "the floor stays at 120 min\n", r.stdout)
        self.assertIn("still over the cap: every entry left was used in the last 120 min or may be held", r.stdout)
        self.assertIn("gocache-cap: reclaimed-bytes: 0\n", r.stdout)

    def test_with_no_go_command_running_the_line_is_still_70_min_back(self) -> None:
        # Go refreshes an entry's mtime only when it is over an hour old, so a build that starts while
        # find walks can be using an entry unused for 45 min by its mtime. The cache has had a new entry
        # within the hour it is given as its idle time, so it does not go whole either.
        gone = self.entry("older-d", 75 * MIN, size=19)
        kept = self.entry("recent-d", 45 * MIN)
        r = self.run_cap(STUB_DF_TABLE=self.disk(NEARLY_FULL), GOCACHE_IDLE_MIN="60", **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(gone.exists(), r.stdout)
        self.assertTrue(kept.exists(), r.stdout)
        self.assertIn("lose every entry unused for 70 min", r.stdout)
        self.assertIn("no go command was running", r.stdout)
        self.assertIn("gocache-cap: reclaimed-bytes: 19\n", r.stdout)

    def test_a_running_go_command_whose_line_is_past_the_cap_age_holds_it(self) -> None:
        # Running for 60 min, it may hold every entry used in the last 130 min.
        held = self.entry("held-d", 100 * MIN)
        r = self.run_cap(SELF + go(60 * MIN), STUB_DF_TABLE=self.disk(NEARLY_FULL), **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(held.exists(), r.stdout)
        self.assertIn("gocache-cap: /mnt/scratch 97.7% used, over the low-space mark of 90% used, but a running go "
                      "command may hold any entry used in the last 130 min, so past the cap the floor stays at 120 "
                      "min\n", r.stdout)
        self.assertIn("gocache-cap: reclaimed-bytes: 0\n", r.stdout)

    def test_exactly_at_the_mark_is_not_over_it(self) -> None:
        cool = self.entry("cool-d", 100 * MIN)
        r = self.run_cap(STUB_DF_TABLE=self.disk("9000 1000 /mnt/scratch"), **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(cool.exists(), r.stdout)
        self.assertIn("/mnt/scratch 90.0% used, at or under the low-space mark of 90% used", r.stdout)

    def test_a_full_disk_df_prints_negative_space_for_is_over_the_mark(self) -> None:
        # GNU df prints available space below zero once root's reserved blocks are in use.
        cool = self.entry("cool-d", 100 * MIN, size=29)
        full = self.disk("9900 -100 /mnt/scratch")
        r = self.run_cap(STUB_DF_TABLE=full, **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(cool.exists(), r.stdout)
        self.assertNotIn("df reported no filesystem", r.stdout)
        self.assertIn("gocache-cap: /mnt/scratch 100.0% used, over the low-space mark of 90% used: past the cap",
                      r.stdout)
        self.assertIn("gocache-cap: reclaimed-bytes: 29\n", r.stdout)

    def test_a_mark_of_100_is_off_even_on_a_full_disk(self) -> None:
        cool = self.entry("cool-d", 100 * MIN)
        r = self.run_cap(STUB_DF_TABLE=self.disk("9900 -100 /mnt/scratch"), GOCACHE_LOW_USED_PCT="100",
                         **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(cool.exists(), r.stdout)
        self.assertIn("/mnt/scratch 100.0% used, at or under the low-space mark of 100% used", r.stdout)

    def test_the_mark_is_a_setting(self) -> None:
        cool = self.entry("cool-d", 100 * MIN)
        for mark in ("98", "0098"):
            r = self.run_cap(STUB_DF_TABLE=self.disk(NEARLY_FULL), GOCACHE_LOW_USED_PCT=mark, **OVER_THE_CAP)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertTrue(cool.exists(), r.stdout)
            self.assertIn("/mnt/scratch 97.7% used, at or under the low-space mark of 98% used", r.stdout)

    def test_a_mark_that_is_not_a_percentage_is_refused(self) -> None:
        old = self.entry("old-d", 10 * 60 * MIN)
        # 18446744073709551616 is 2**64, which bash arithmetic wraps to 0, a mark every disk is over.
        for mark in ("101", "1000", "18446744073709551616", "ninety", "-5"):
            r = self.run_cap(STUB_DF_TABLE=self.disk(HALF_FULL), GOCACHE_LOW_USED_PCT=mark, **OVER_THE_CAP)
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
            self.assertIn("GOCACHE_LOW_USED_PCT must be a whole number from 0 to 100", r.stderr)
            self.assertTrue(old.exists(), r.stdout)

    def test_only_the_caches_on_the_nearly_full_filesystem_lose_more(self) -> None:
        other = self.make_cache(self.root / "home-cache" / "go-build")
        self.env["GOCACHE_CAP_ROOTS"] = f"{self.cache} {other}"
        on_scratch = self.entry("cool-d", 100 * MIN, size=23)
        on_home = self.entry("cool-d", 100 * MIN, cache=other)
        table = self.disk(NEARLY_FULL) + self.disk(f"{TOTAL // 2} {TOTAL // 2} /home", other)
        r = self.run_cap(STUB_DF_TABLE=table, **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(on_scratch.exists(), r.stdout)
        self.assertTrue(on_home.exists(), r.stdout)
        self.assertIn("gocache-cap: /mnt/scratch 97.7% used, over the low-space mark of 90% used: past the cap",
                      r.stdout)
        self.assertIn("still over the cap: every entry left was used in the last 120 min (70 min in the caches over "
                      "the low-space mark)", r.stdout)
        self.assertIn("gocache-cap: reclaimed-bytes: 23\n", r.stdout)

    def test_under_the_cap_a_nearly_full_disk_changes_nothing(self) -> None:
        cool = self.entry("cool-d", 100 * MIN)
        r = self.run_cap(STUB_DF_TABLE=self.disk(NEARLY_FULL), GOCACHE_TRIM_BYTES="0",
                         GOCACHE_CAP_BYTES="1000000000")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(cool.exists(), r.stdout)
        self.assertNotIn("low-space", r.stdout)
        self.assertIn("gocache-cap: reclaimed-bytes: 0\n", r.stdout)

    def test_a_cache_df_does_not_report_keeps_the_cap_age(self) -> None:
        cool = self.entry("cool-d", 100 * MIN)
        r = self.run_cap(STUB_DF_RAW="", STUB_DF_RC="1", **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(cool.exists(), r.stdout)
        self.assertIn("gocache-cap: df reported no filesystem for 1 Go build cache, so past the cap it keeps the "
                      "120-min floor\n", r.stdout)
        self.assertIn("gocache-cap: reclaimed-bytes: 0\n", r.stdout)


if __name__ == "__main__":
    unittest.main()
