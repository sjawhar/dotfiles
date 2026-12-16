#!/usr/bin/env python3
"""devbox/gocache-cap names the go command whose line keeps the caches over the cap.

On 2026-12-16 at 05:28Z, with /mnt/scratch 99% used, a hand run of gocache-cap reclaimed 0 B: one
census `go test -timeout 0`, started at 02:42Z, was the oldest running go command, and its line held
every trim back. The log gave only its pid and age. When the caches stay over the cap and that line
kept entries the age floors would otherwise have deleted, the run now says which command it is
(pid, user, start, working directory) and how many bytes it holds, so whoever reads the log knows
which workload to stop. It never reads the command's environment.

Technique: the ps, go and df stubs and the scratch /proc of test_gocache_cap_guard, with the stubbed
go command's working directory written there as a symlink.
"""

from __future__ import annotations

import os
import pwd
import re

from scripts.tests.test_gocache_cap_guard import HOUR, MIN, NO_AGES, SELF, Harness, go
from scripts.tests.test_gocache_cap_low_space import NEARLY_FULL, OVER_THE_CAP

LONG = 2 * HOUR  # a go command running this long holds everything newer than 3 h 10 min.
STAMP = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"


def unassigned_uid() -> int:
    """A uid with no passwd entry here, as an agent box's uid 101000 has none on the host."""
    uid = 101000
    while True:
        try:
            _ = pwd.getpwuid(uid)
        except KeyError:
            return uid
        uid += 1


class GocacheCapBlocker(Harness):
    def blocker(self, stdout: str) -> str:
        found = [line for line in stdout.splitlines() if "held back by the oldest running go command" in line]
        self.assertEqual(len(found), 1, stdout)
        return found[0]

    def test_the_log_names_the_go_command_that_holds_the_caches_over_the_cap(self) -> None:
        # Entries 2 h and 3 h old: newer than its line (3 h 10 min back), older than the 70 minutes every
        # line keeps. Deleting them could break the build; the log says who holds them and how much.
        kept = [self.entry("two-d", 2 * HOUR, size=77), self.entry("three-d", 3 * HOUR, size=23)]
        _ = self.entry("recent-d", 30 * MIN, size=1000)
        work = self.root / "census"
        work.mkdir()
        (self.proc / "4242").mkdir()
        (self.proc / "4242" / "cwd").symlink_to(work)
        r = self.run_cap(SELF + go(LONG), **NO_AGES)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual([p for p in kept if not p.exists()], [], r.stdout)
        user = pwd.getpwuid(os.getuid()).pw_name
        self.assertRegex(self.blocker(r.stdout), re.compile(
            r"^gocache-cap: held back by the oldest running go command, which may still open those entries: "
            rf"pid 4242 \(user {re.escape(user)}, started {STAMP}, cwd {re.escape(str(work))}\) holds 100 bytes "
            r"the age floors would have deleted\. Stop that workload to free them; gocache-cap never deletes what "
            r"a running build may open$"))
        self.assertIn("still over the cap", r.stdout)
        self.assert_go_never_ran()

    def test_a_command_of_a_user_with_no_name_and_an_unreadable_cwd_is_still_named(self) -> None:
        uid = unassigned_uid()
        _ = self.entry("two-d", 2 * HOUR)
        r = self.run_cap(SELF + go(LONG, pid=777, uid=uid), **NO_AGES)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"pid 777 (user uid {uid}, started ", self.blocker(r.stdout))
        self.assertIn(", cwd unreadable) holds 100 bytes", self.blocker(r.stdout))

    def test_only_what_the_age_floor_would_have_deleted_counts(self) -> None:
        # The default 120-min floor keeps a 100-min entry anyway, so only the 150-min one is held back.
        _ = self.entry("hundred-d", 100 * MIN, size=11)
        _ = self.entry("one-fifty-d", 150 * MIN, size=13)
        r = self.run_cap(SELF + go(LONG), **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(" holds 13 bytes the age floors would have deleted", self.blocker(r.stdout))

    def test_on_a_nearly_full_disk_the_floor_is_the_hour_and_margin(self) -> None:
        # Over the low-space mark, with no go command the caches would lose every entry unused for 70 min,
        # so the 100-min entry is held back too.
        _ = self.entry("hundred-d", 100 * MIN, size=11)
        _ = self.entry("one-fifty-d", 150 * MIN, size=13)
        r = self.run_cap(SELF + go(LONG), STUB_DF_TABLE=f"{self.cache} {NEARLY_FULL}\n", **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(" holds 24 bytes the age floors would have deleted", self.blocker(r.stdout))

    def test_no_command_is_named_when_its_line_holds_nothing_back(self) -> None:
        # A go command 10 min old draws its line 80 min back; the 120-min floor is behind it.
        _ = self.entry("hundred-d", 100 * MIN)
        r = self.run_cap(SELF + go(10 * MIN), **OVER_THE_CAP)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("still over the cap", r.stdout)
        self.assertNotIn("held back by", r.stdout)

    def test_no_command_is_named_when_none_runs_or_the_caps_are_met(self) -> None:
        _ = self.entry("recent-d", 30 * MIN)
        r = self.run_cap(SELF, **NO_AGES)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("still over the cap", r.stdout)
        self.assertNotIn("held back by", r.stdout)
        _ = self.entry("two-d", 2 * HOUR)
        r = self.run_cap(SELF + go(LONG), GOCACHE_TRIM_BYTES="0", GOCACHE_CAP_BYTES="1000000000")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("held back by", r.stdout)
