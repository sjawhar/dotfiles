#!/usr/bin/env python3
"""shims/go never lets `go clean` clear a cache every session on the box shares: a clean that names a cache runs
against a new empty private cache in place of a shared one, and every other call runs the real go unchanged.

On sami-devbox on 2026-12-17 a subagent ran `GOTOOLCHAIN=go1.26.10 go clean -cache` to time a cold compile. That
emptied the box's shared GOCACHE, and other sessions' running `go test` builds failed.

Technique: a stub go past shims/ on PATH records its arguments, the caches it was given and how many entries each
held, and can exit with a chosen status. The shared caches are paths under /mnt/scratch/<user> and /mnt/nvme/<user> for
a user name no machine has: the shim only reads the names, so a stub that records one of them was handed a shared
cache. Each case runs under BoundedTestCase.launch with an environment built from nothing.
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
{
    printf 'GOCACHE=%s\n' "${GOCACHE-}"
    printf 'GOMODCACHE=%s\n' "${GOMODCACHE-}"
    printf 'GOTOOLCHAIN=%s\n' "${GOTOOLCHAIN-}"
    for name in GOCACHE GOMODCACHE; do
        dir=${!name-}
        if [[ -d $dir ]]; then printf '%s_ENTRIES=%s\n' "$name" "$(ls -A "$dir" | wc -l)"; fi
    done
} > "$GO_LOG.env"
# What go leaves in a module cache it fills: directories without write access.
if [[ -n ${GO_STUB_FILL:-} ]]; then mkdir -p "$GOMODCACHE/m@v1/sub" && chmod -R a-w "$GOMODCACHE/m@v1"; fi
# A signal for the shim while go runs.
if [[ -n ${GO_STUB_TERM_PARENT:-} ]]; then kill -TERM "$PPID"; exec sleep 30; fi
echo "LABEL go ran"
exit "${GO_EXIT:-0}"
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
            "GOCACHE": SHARED_GOCACHE,
            "GOMODCACHE": SHARED_GOMODCACHE,
        }

    def go(self, *args: str, **extra: str | None) -> subprocess.CompletedProcess[str]:
        """The shim with ARGS in the shared caches' environment, EXTRA added; a variable EXTRA sets to None is
        removed."""
        self.log.unlink(missing_ok=True)
        env = {name: value for name, value in {**self.env, **extra}.items() if value is not None}
        result: subprocess.CompletedProcess[str] = self.launch([str(GO), *args], cwd=self.root, env=env, timeout=60)
        return result

    def ran(self) -> list[str] | None:
        """The stub that ran and the arguments it was given; None when no go ran."""
        return self.log.read_text(encoding="utf-8").split("\0")[:-1] if self.log.exists() else None

    def seen(self) -> dict[str, str]:
        """What the stub saw: each variable it records, and NAME_ENTRIES for each cache directory that existed."""
        seen: dict[str, str] = {}
        for line in Path(f"{self.log}.env").read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            seen[key] = value
        return seen

    def assert_private(self, result: subprocess.CompletedProcess[str], args: list[str], shared: dict[str, str],
                       status: int = 0) -> None:
        """The call ran with ARGS and exited STATUS, each cache SHARED names replaced by a new empty directory that is
        gone afterwards, and the one notice naming the shared caches on stderr."""
        self.assertEqual(result.returncode, status, result.stderr)
        self.assertEqual(self.ran(), ["after", *args])
        seen = self.seen()
        for name, value in shared.items():
            given = seen[name]
            self.assertNotEqual(given, value)
            self.assertTrue(given.startswith((str(self.tmpdir) + "/", "/tmp/")), given)
            self.assertEqual(seen.get(f"{name}_ENTRIES"), "0", f"{name} was not a new empty directory")
            self.assertFalse(Path(given).exists(), f"the private {name} {given} was left behind")
        for name in {"GOCACHE", "GOMODCACHE"} - shared.keys():
            self.assertEqual(seen[name], self.env[name], f"{name} was replaced although the call cannot clear it")
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn(" and ".join(f"{name}={value}" for name, value in shared.items()), result.stderr)
        self.assertIn("which every session on this box shares", result.stderr)
        self.assertIn("to time a cold build use GOCACHE=$(mktemp -d)", result.stderr)
        self.assertIn("go test -count=1 rather than go clean -testcache", result.stderr)

    def assert_unchanged(self, result: subprocess.CompletedProcess[str], args: list[str], **caches: str) -> None:
        """The call ran the real go with ARGS and the caches it had (CACHES where a case set its own), silently."""
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.ran(), ["after", *args])
        self.assertEqual(result.stdout, "after go ran\n")
        self.assertEqual(result.stderr, "")
        seen = self.seen()
        for name in ("GOCACHE", "GOMODCACHE"):
            self.assertEqual(seen[name], caches.get(name, self.env[name]))

    def test_any_wording_of_a_cache_flag_gets_an_empty_private_gocache(self) -> None:
        # Each case: what it shows, the arguments, and the environment it adds.
        cases: tuple[tuple[str, list[str], dict[str, str]], ...] = (
            ("-cache", ["clean", "-cache"], {}),
            ("--cache", ["clean", "--cache"], {}),
            ("any letter case", ["clean", "-CACHE"], {"GOFLAGS": "-x"}),
            ("-fuzzcache", ["clean", "-fuzzcache"], {}),
            ("-testcache", ["clean", "-testcache"], {}),
            ("a later -cache=false is the value of -tags", ["clean", "-cache", "-tags", "-cache=false"], {}),
            ("GOFLAGS quoted as go reads it", ["clean"], {"GOFLAGS": "'-cache'"}),
            ("GOFLAGS split by a newline", ["clean"], {"GOFLAGS": "-x\n-cache"}),
            ("-C before the subcommand", ["-C", "/", "clean", "-cache"], {}),
            ("--C= and -- before the subcommand", ["--C=/", "--", "clean", "-cache"], {}),
            ("GOTOOLCHAIN", ["clean", "-cache"], {"GOTOOLCHAIN": "go1.26.10"}),
        )
        for case, args, extra in cases:
            with self.subTest(case=case):
                self.assert_private(self.go(*args, **extra), args, {"GOCACHE": SHARED_GOCACHE})
                self.assertEqual(self.seen()["GOTOOLCHAIN"], extra.get("GOTOOLCHAIN", ""))

    def test_a_shared_gocache_is_found_as_go_env_finds_it(self) -> None:
        env_file = self.xdg / "go" / "env"
        env_file.parent.mkdir()
        env_file.write_text(f"GOCACHE=/tmp/not-this-one\nGOPRIVATE=example.com\nGOCACHE={SHARED_GOCACHE}\n",
                            encoding="utf-8")
        link = self.tmpdir / "cache-link"
        link.symlink_to(SHARED_GOCACHE)
        cases: tuple[tuple[str, str, dict[str, str | None]], ...] = (
            ("Go's env file", SHARED_GOCACHE, {"GOCACHE": None}),
            ("an empty variable reads the env file", SHARED_GOCACHE, {"GOCACHE": ""}),
            ("the default under XDG_CACHE_HOME", f"{NVME}/cache/go-build",
             {"GOCACHE": None, "GOENV": "off", "XDG_CACHE_HOME": f"{NVME}/cache"}),
            ("a link to the shared cache", str(link), {"GOCACHE": str(link)}),
            ("a user's whole directory", SCRATCH, {"GOCACHE": SCRATCH}),
            ("a path through ..", f"{SCRATCH}/../no-such-user-go-shim-test/gocache",
             {"GOCACHE": f"{SCRATCH}/../no-such-user-go-shim-test/gocache"}),
            ("a relative path", "gocache", {"GOCACHE": "gocache"}),
        )
        for case, shown, extra in cases:
            with self.subTest(case=case):
                self.assert_private(self.go("clean", "-cache", **extra), ["clean", "-cache"], {"GOCACHE": shown})
        with self.subTest(case="GOFLAGS in Go's env file"):
            env_file.write_text("GOFLAGS='-cache'\n", encoding="utf-8")
            self.assert_private(self.go("clean"), ["clean"], {"GOCACHE": SHARED_GOCACHE})

    def test_modcache_gets_an_empty_private_gomodcache_too(self) -> None:
        both = {"GOCACHE": SHARED_GOCACHE, "GOMODCACHE": SHARED_GOMODCACHE}
        self.assert_private(self.go("clean", "-modcache", GO_STUB_FILL="1"), ["clean", "-modcache"], both)
        relative = {"GOCACHE": SHARED_GOCACHE, "GOMODCACHE": "mod"}
        self.assert_private(self.go("clean", "-modcache", GOMODCACHE="mod"), ["clean", "-modcache"], relative)
        # With no GOMODCACHE, the first GOPATH entry's pkg/mod.
        from_gopath = {"GOCACHE": SHARED_GOCACHE, "GOMODCACHE": f"{NVME}/go/pkg/mod"}
        self.assert_private(self.go("clean", "-modcache", GOMODCACHE=None, GOPATH=f"{NVME}/go:/tmp/other"),
                            ["clean", "-modcache"], from_gopath)

    def test_a_dry_run_and_a_failure_keep_gos_status(self) -> None:
        self.assert_private(self.go("clean", "-n", "-cache"), ["clean", "-n", "-cache"], {"GOCACHE": SHARED_GOCACHE})
        self.assert_private(self.go("clean", "-cache", GO_EXIT="3"), ["clean", "-cache"], {"GOCACHE": SHARED_GOCACHE},
                            status=3)

    def test_a_signal_for_the_shim_ends_go_and_removes_the_private_cache(self) -> None:
        result = self.go("clean", "-cache", GO_STUB_TERM_PARENT="1")
        self.assertEqual(result.returncode, 128 + 15, result.stderr)
        given = self.seen()["GOCACHE"]
        self.assertNotEqual(given, SHARED_GOCACHE)
        self.assertFalse(Path(given).exists(), f"the private GOCACHE {given} was left behind")

    def test_a_private_cache_is_cleaned_for_real(self) -> None:
        private = str(self.tmpdir / "tmp.Ab3dE5fG7h")
        self.assert_unchanged(self.go("clean", "-cache", GOCACHE=private), ["clean", "-cache"], GOCACHE=private)
        # On the box TMPDIR is on scratch (a session's <scratch>/session-tmp/<pid>-<suffix>), so $(mktemp -d) is too.
        tmpdir = f"{SCRATCH}/session-tmp/4242-AbCdEfGh"
        on_scratch = f"{tmpdir}/tmp.Ab3dE5fG7h"
        self.assert_unchanged(self.go("clean", "-cache", GOCACHE=on_scratch, TMPDIR=tmpdir), ["clean", "-cache"],
                              GOCACHE=on_scratch)

    def test_a_tmpdir_frees_only_what_is_below_it(self) -> None:
        # Neither TMPDIR exists, so the private cache is made under /tmp.
        tmpdir = f"{SCRATCH}/session-tmp/4242-AbCdEfGh"
        self.assert_private(self.go("clean", "-cache", GOCACHE=tmpdir, TMPDIR=tmpdir), ["clean", "-cache"],
                            {"GOCACHE": tmpdir})
        self.assert_private(self.go("clean", "-cache", TMPDIR=SCRATCH), ["clean", "-cache"],
                            {"GOCACHE": SHARED_GOCACHE})

    def test_a_clean_that_names_no_cache_keeps_the_caches(self) -> None:
        for args in (["clean"], ["clean", "-i", "-r", "-x", "./..."]):
            with self.subTest(args=args):
                self.assert_unchanged(self.go(*args), args)

    def test_other_commands_pass_through_with_their_arguments_intact(self) -> None:
        for args in (["build", "-o", "out dir/bin", "-ldflags=-s -w", "", "./..."],
                     ["test", "-run", "TestClean|TestCache$", "-count=1", "./pkg", "-args", "-cache", "line\nbreak"],
                     ["env", "GOCACHE"]):
            with self.subTest(args=args):
                self.assert_unchanged(self.go(*args, GOTOOLCHAIN="go1.26.10"), args)

    def test_runs_the_first_go_past_its_own_path_entry(self) -> None:
        write_executable(self.root / "before" / "go", STUB.replace("LABEL", "before"))
        result = self.go("version", PATH=f"{self.root / 'before'}:{SHIMS}:{self.root / 'after'}:/usr/bin:/bin")
        self.assert_unchanged(result, ["version"])

    def test_a_wrapper_that_hands_the_call_back_passes_it_to_the_next_go(self) -> None:
        # The wrapper past the shim finds the shim again, first on PATH; without the shim's mark the two exec each other
        # until the timeout kills them. A clean that names a cache runs go as a child, which carries the mark too.
        write_executable(self.root / "wrapper" / "go", HAND_BACK)
        path = f"{SHIMS}:{self.root / 'wrapper'}:{self.root / 'after'}:/usr/bin:/bin"
        wrapper_log = self.root / "go.log.wrapper"
        self.assert_unchanged(self.go("build", "./...", PATH=path), ["build", "./..."])
        self.assertEqual(wrapper_log.read_text(encoding="utf-8"), "wrapper ran\n")
        wrapper_log.unlink()
        self.assert_private(self.go("clean", "-cache", PATH=path), ["clean", "-cache"], {"GOCACHE": SHARED_GOCACHE})
        self.assertEqual(wrapper_log.read_text(encoding="utf-8"), "wrapper ran\n")


if __name__ == "__main__":
    unittest.main()
