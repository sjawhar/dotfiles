#!/usr/bin/env python3
"""shims/go refuses a `go clean` that would clear a cache every session on the box shares, and runs the real go
unchanged for every other call.

On sami-devbox on 2026-12-17 a subagent ran `GOTOOLCHAIN=go1.26.10 go clean -cache` to time a cold compile. That
emptied the box's shared GOCACHE, and other sessions' running `go test` builds failed.

Technique: a stub go past shims/ on PATH records the arguments it was given, so a refused call leaves no record. The
shared caches are paths under /mnt/scratch/<user> and /mnt/nvme/<user> for a user name no machine has: the shim only
reads the names, and the stub never touches them. Each case runs under BoundedTestCase.launch with an environment
built from nothing.
"""
from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

from bounded_launch import BoundedTestCase, write_executable

SHIMS = Path(__file__).resolve().parents[1]
GO = SHIMS / "go"
SCRATCH = "/mnt/scratch/no-such-user-go-shim-test"
NVME = "/mnt/nvme/no-such-user-go-shim-test"
SHARED_GOCACHE = f"{SCRATCH}/gocache"
SHARED_GOMODCACHE = f"{NVME}/gomodcache"
STUB = r"""#!/bin/bash
printf '%s\0' LABEL "$@" > "$GO_LOG"
echo "LABEL go ran"
"""

# A wrapper as a super fan pod's /work/fan-bin/go is one: it execs the first go on PATH other than itself.
HAND_BACK = r"""#!/bin/bash
printf 'wrapper ran\n' >> "$GO_LOG.wrapper"
here=$(cd -- "$(dirname -- "$0")" && pwd -P)
IFS=:
for dir in $PATH; do
    [[ -n "$dir" && "$(cd -- "$dir" 2>/dev/null && pwd -P)" != "$here" ]] || continue
    if [[ -f "$dir/go" && -x "$dir/go" ]]; then exec "$dir/go" "$@"; fi
done
exit 127
"""


class GoShim(BoundedTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.log: Path
        self.env: dict[str, str]

    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        self.log = self.root / "go.log"
        write_executable(self.root / "after" / "go", STUB.replace("LABEL", "after"))
        self.env = {
            "PATH": f"{SHIMS}:{self.root / 'after'}:/usr/bin:/bin",
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "LANG": "C.UTF-8",
            "GO_LOG": str(self.log),
        }

    def go(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        self.log.unlink(missing_ok=True)
        result: subprocess.CompletedProcess[str] = self.launch([str(GO), *args], cwd=self.root, env={**self.env, **extra},
                                                               timeout=60)
        return result

    def ran(self) -> list[str] | None:
        """The stub that ran and the arguments it was given; None when no go ran."""
        return self.log.read_text(encoding="utf-8").split("\0")[:-1] if self.log.exists() else None

    def assert_refused(self, result: subprocess.CompletedProcess[str], name: str) -> None:
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIsNone(self.ran(), "the real go ran although the call was refused")
        self.assertEqual(result.stdout, "")
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn("is shared by every session on this box", result.stderr)
        self.assertIn(f"for a cold build use {name}=$(mktemp -d)", result.stderr)

    def assert_ran(self, result: subprocess.CompletedProcess[str], *args: str) -> None:
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), ["after", *args])
        self.assertEqual(result.stdout, "after go ran\n")
        self.assertEqual(result.stderr, "")

    def test_a_shared_gocache_refuses_clean_cache_and_fuzzcache(self) -> None:
        calls = (
            ["clean", "-cache"],
            ["clean", "--cache"],
            ["clean", "-cache=true"],
            ["clean", "-cache=false", "-cache=1"],
            ["clean", "-x", "-tags", "a b", "-cache", "./..."],
            ["clean", "-fuzzcache"],
            ["-C", "/", "clean", "-cache"],
            ["--C=/", "--", "clean", "-cache"],
        )
        for gocache in (SHARED_GOCACHE, f"{NVME}/gocache", SCRATCH, f"{SCRATCH}/../no-such-user-go-shim-test/gocache"):
            for args in calls:
                with self.subTest(gocache=gocache, args=args):
                    self.assert_refused(self.go(*args, GOCACHE=gocache), "GOCACHE")

    def test_gotoolchain_does_not_get_past_the_refusal(self) -> None:
        self.assert_refused(self.go("clean", "-cache", GOCACHE=SHARED_GOCACHE, GOTOOLCHAIN="go1.26.10"), "GOCACHE")

    def test_the_cache_is_found_as_go_env_finds_it(self) -> None:
        env_file = self.xdg / "go" / "env"
        env_file.parent.mkdir()
        env_file.write_text(f"GOCACHE=/tmp/not-this-one\nGOPRIVATE=example.com\nGOCACHE={SHARED_GOCACHE}\n", encoding="utf-8")
        other_file = self.root / "goenv"
        other_file.write_text(f"GOCACHE={self.tmpdir / 'private'}\nGOFLAGS=-cache\n", encoding="utf-8")
        link = self.tmpdir / "cache-link"
        link.symlink_to(SHARED_GOCACHE)
        # Each case: what it shows, the arguments after `clean`, and the environment it adds.
        refused: tuple[tuple[str, list[str], dict[str, str]], ...] = (
            ("Go's env file", ["-cache"], {}),
            ("an empty variable reads the env file", ["-cache"], {"GOCACHE": ""}),
            ("GOFLAGS", [], {"GOENV": "off", "GOFLAGS": "-x -cache", "GOCACHE": SHARED_GOCACHE}),
            ("GOFLAGS in GOENV's file, the cache in the environment", [], {"GOENV": str(other_file), "GOCACHE": SHARED_GOCACHE}),
            ("the default under XDG_CACHE_HOME", ["-cache"], {"GOENV": "off", "XDG_CACHE_HOME": f"{NVME}/cache"}),
            ("a link to the shared cache", ["-cache"], {"GOCACHE": str(link)}),
        )
        for case, args, extra in refused:
            with self.subTest(case=case):
                self.assert_refused(self.go("clean", *args, **extra), "GOCACHE")
        ran = (
            ("the variable wins over the env file", {"GOCACHE": str(self.tmpdir / "private")}),
            ("GOENV names another file", {"GOENV": str(other_file)}),
            ("GOENV=off reads no file", {"GOENV": "off"}),
        )
        for case, extra in ran:
            with self.subTest(case=case):
                self.assert_ran(self.go("clean", "-cache", **extra), "clean", "-cache")

    def test_a_private_gocache_runs_clean_cache(self) -> None:
        self.assert_ran(self.go("clean", "-cache", GOCACHE=str(self.tmpdir / "tmp.Ab3dE5fG7h")), "clean", "-cache")

    def test_a_mktemp_cache_below_a_tmpdir_on_scratch_runs_clean_cache(self) -> None:
        # On the box TMPDIR is on scratch (a session's <scratch>/session-tmp/<pid>-<suffix>), so $(mktemp -d) is too.
        tmpdir = f"{SCRATCH}/session-tmp/4242-AbCdEfGh"
        self.assert_ran(self.go("clean", "-cache", GOCACHE=f"{tmpdir}/tmp.Ab3dE5fG7h", TMPDIR=tmpdir), "clean", "-cache")
        self.assert_refused(self.go("clean", "-cache", GOCACHE=SHARED_GOCACHE, TMPDIR=tmpdir), "GOCACHE")
        self.assert_refused(self.go("clean", "-cache", GOCACHE=tmpdir, TMPDIR=tmpdir), "GOCACHE")
        # A TMPDIR that is a user's whole directory makes nothing in it private.
        self.assert_refused(self.go("clean", "-cache", GOCACHE=SHARED_GOCACHE, TMPDIR=SCRATCH), "GOCACHE")

    def test_a_shared_gomodcache_refuses_clean_modcache(self) -> None:
        self.assert_refused(self.go("clean", "-modcache", GOMODCACHE=SHARED_GOMODCACHE), "GOMODCACHE")
        # With no GOMODCACHE, the first GOPATH entry's pkg/mod.
        self.assert_refused(self.go("clean", "-modcache", GOPATH=f"{NVME}/go:/tmp/other"), "GOMODCACHE")
        self.assert_ran(self.go("clean", "-modcache", GOMODCACHE=str(self.tmpdir / "mod"), GOCACHE=SHARED_GOCACHE),
                        "clean", "-modcache")

    def test_clean_without_those_flags_runs(self) -> None:
        shared = {"GOCACHE": SHARED_GOCACHE, "GOMODCACHE": SHARED_GOMODCACHE}
        for args in (["clean"], ["clean", "-testcache", "-i", "-r", "./..."], ["clean", "-cache=false"],
                     ["clean", "-cache", "-cache=f"], ["clean", "--", "-cache"]):
            with self.subTest(args=args):
                self.assert_ran(self.go(*args, **shared), *args)

    def test_build_and_test_pass_through_with_their_arguments_intact(self) -> None:
        shared = {"GOCACHE": SHARED_GOCACHE, "GOMODCACHE": SHARED_GOMODCACHE, "GOTOOLCHAIN": "go1.26.10"}
        for args in (["build", "-o", "out dir/bin", "-ldflags=-s -w", "", "./..."],
                     ["test", "-run", "TestClean|TestCache$", "-count=1", "./pkg", "-args", "-cache", "line\nbreak"]):
            with self.subTest(args=args):
                self.assert_ran(self.go(*args, **shared), *args)

    def test_runs_the_first_go_past_its_own_path_entry(self) -> None:
        write_executable(self.root / "before" / "go", STUB.replace("LABEL", "before"))
        result = self.go("version", PATH=f"{self.root / 'before'}:{SHIMS}:{self.root / 'after'}:/usr/bin:/bin")
        self.assert_ran(result, "version")

    def test_a_wrapper_that_hands_the_call_back_passes_it_to_the_next_go(self) -> None:
        # The wrapper past the shim finds the shim again, first on PATH; without the shim's mark the two exec each other
        # until the timeout kills them.
        write_executable(self.root / "wrapper" / "go", HAND_BACK)
        result = self.go("build", "./...", PATH=f"{SHIMS}:{self.root / 'wrapper'}:{self.root / 'after'}:/usr/bin:/bin")
        self.assert_ran(result, "build", "./...")
        self.assertEqual((self.root / "go.log.wrapper").read_text(encoding="utf-8"), "wrapper ran\n")


if __name__ == "__main__":
    unittest.main()
