#!/usr/bin/env python3
"""shims/go never lets `go clean` clear a cache every session on the box shares: a clean that names a cache runs
against a new empty private cache in place of a shared one, and every other call runs the real go unchanged.

On sami-devbox on 2026-12-17 a subagent ran `GOTOOLCHAIN=go1.26.10 go clean -cache` to time a cold compile. That
emptied the box's shared GOCACHE, and other sessions' running `go test` builds failed.

Technique: a stub go past shims/ on PATH. Asked `go env`, it names GOCACHE, GOMODCACHE and GOFLAGS from the
environment, else from $GOROOT/go.env, as go does. Any other call records its arguments, the caches it would act on
and how many entries each held, and can exit with a chosen status. The shared caches are paths under
/mnt/scratch/<user> and /mnt/nvme/<user> for a user name no machine has: the shim only reads the names, so a stub that
records one of them for a clean would have cleared the shared cache. GoRootGoEnvWithTheRealGo runs the real go where
one is on PATH. Each case runs under BoundedTestCase.launch with an environment built from nothing.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import unittest
from pathlib import Path

from bounded_launch import BoundedTestCase, base_environment, write_executable

SHIMS = Path(__file__).resolve().parents[1]
GO = SHIMS / "go"
SCRATCH = "/mnt/scratch/no-such-user-go-shim-test"
NVME = "/mnt/nvme/no-such-user-go-shim-test"
SHARED_GOCACHE = f"{SCRATCH}/gocache"
SHARED_GOMODCACHE = f"{NVME}/gomodcache"
GO_ENV_CALL = ["env", "GOCACHE", "GOMODCACHE", "GOFLAGS"]
STUB = r"""#!/bin/bash
# setting NAME: NAME from the environment, else from $GOROOT/go.env, as go reads it.
setting() {
    local value="${!1-}" line
    if [[ -z $value && -n ${GOROOT-} && -f $GOROOT/go.env ]]; then
        while IFS= read -r line; do [[ $line != "$1="* ]] || value=${line#*=}; done < "$GOROOT/go.env"
    fi
    printf '%s' "$value"
}
args=("$@")
i=0
case "${args[0]-}" in -C | --C) i=2 ;; -C=* | --C=*) i=1 ;; esac
[[ "${args[i]-}" != -- ]] || i=$((i + 1))
if [[ "${args[i]-}" == env ]]; then
    printf '%s\0' "$@" > "$GO_LOG.goenv"
    [[ -z ${GO_STUB_ENV_FAIL:-} ]] || exit 1
    for name in "${args[@]:i+1}"; do setting "$name"; echo; done
    exit 0
fi
printf '%s\0' LABEL "$@" > "$GO_LOG"
{
    printf 'GOCACHE=%s\n' "$(setting GOCACHE)"
    printf 'GOMODCACHE=%s\n' "$(setting GOMODCACHE)"
    printf 'GOTOOLCHAIN=%s\n' "${GOTOOLCHAIN-}"
    for name in GOCACHE GOMODCACHE; do
        dir=$(setting "$name")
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

NOTICE = ("which every session on this box shares", "to time a cold build use GOCACHE=$(mktemp -d)",
          "go test -count=1 rather than go clean -testcache")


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
        for log in (self.log, Path(f"{self.log}.goenv")):
            log.unlink(missing_ok=True)
        env = {name: value for name, value in {**self.env, **extra}.items() if value is not None}
        result: subprocess.CompletedProcess[str] = self.launch([str(GO), *args], cwd=self.root, env=env, timeout=60)
        return result

    def ran(self) -> list[str] | None:
        """The stub that ran and the arguments it was given; None when no go ran."""
        return self.log.read_text(encoding="utf-8").split("\0")[:-1] if self.log.exists() else None

    def asked(self) -> list[str]:
        """The arguments of the shim's `go env` call."""
        return Path(f"{self.log}.goenv").read_text(encoding="utf-8").split("\0")[:-1]

    def seen(self) -> dict[str, str]:
        """What the stub saw: the caches it would act on and GOTOOLCHAIN, and NAME_ENTRIES for each cache that existed."""
        seen: dict[str, str] = {}
        for line in Path(f"{self.log}.env").read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            seen[key] = value
        return seen

    def assert_private(self, result: subprocess.CompletedProcess[str], args: list[str], shared: dict[str, str],
                       status: int = 0, *, shown: str | None = None) -> None:
        """The call ran with ARGS and exited STATUS, each cache SHARED names replaced by a new empty directory that is
        gone afterwards, the others as they were, and the one notice naming the shared caches (SHOWN, when given) on
        stderr."""
        self.assertEqual(result.returncode, status, result.stderr)
        self.assertEqual(self.ran(), ["after", *args])
        seen = self.seen()
        for name, value in shared.items():
            given = seen[name]
            self.assertNotEqual(given, value, f"the clean was handed the shared {name}")
            self.assertTrue(given.startswith((str(self.tmpdir) + "/", "/tmp/")), given)
            self.assertEqual(seen.get(f"{name}_ENTRIES"), "0", f"{name} was not a new empty directory")
            self.assertFalse(Path(given).exists(), f"the private {name} {given} was left behind")
        for name in {"GOCACHE", "GOMODCACHE"} - shared.keys():
            self.assertEqual(seen[name], self.env[name], f"{name} was replaced although the call cannot clear it")
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn(shown or " and ".join(f"{name}={value}" for name, value in shared.items()), result.stderr)
        for part in NOTICE:
            self.assertIn(part, result.stderr)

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
            ("GOTOOLCHAIN", ["clean", "-cache"], {"GOTOOLCHAIN": "go1.26.10"}),
        )
        for case, args, extra in cases:
            with self.subTest(case=case):
                self.assert_private(self.go(*args, **extra), args, {"GOCACHE": SHARED_GOCACHE})
                self.assertEqual(self.seen()["GOTOOLCHAIN"], extra.get("GOTOOLCHAIN", ""))
                self.assertEqual(self.asked(), GO_ENV_CALL)

    def test_go_env_is_asked_in_the_calls_own_directory(self) -> None:
        for prefix in (["-C", "/"], ["--C", "/"], ["-C=/"], ["--C=/", "--"], ["--"]):
            with self.subTest(prefix=prefix):
                args = [*prefix, "clean", "-cache"]
                self.assert_private(self.go(*args), args, {"GOCACHE": SHARED_GOCACHE})
                self.assertEqual(self.asked(), [*prefix, *GO_ENV_CALL])

    def test_a_setting_only_goroot_go_env_holds_still_gets_a_private_cache(self) -> None:
        # A toolchain's $GOROOT/go.env is read by go and shown nowhere in the environment. Each case: what it shows,
        # the go.env line, the arguments, the environment it changes, and the caches the clean must not be handed.
        goroot = self.root / "goroot"
        goroot.mkdir()
        cases: tuple[tuple[str, str, list[str], dict[str, str | None], dict[str, str]], ...] = (
            ("GOFLAGS", "GOFLAGS=-cache", ["clean"], {}, {"GOCACHE": SHARED_GOCACHE}),
            ("GOCACHE", f"GOCACHE={SHARED_GOCACHE}", ["clean", "-cache"], {"GOCACHE": None},
             {"GOCACHE": SHARED_GOCACHE}),
            ("GOMODCACHE", f"GOMODCACHE={SHARED_GOMODCACHE}", ["clean", "-modcache"], {"GOMODCACHE": None},
             {"GOCACHE": SHARED_GOCACHE, "GOMODCACHE": SHARED_GOMODCACHE}),
        )
        for case, line, args, extra, shared in cases:
            with self.subTest(case=case):
                (goroot / "go.env").write_text(f"GOPROXY=https://proxy.golang.org,direct\n{line}\n", encoding="utf-8")
                self.assert_private(self.go(*args, GOROOT=str(goroot), **extra), args, shared)

    def test_the_shims_own_rule_for_a_shared_cache(self) -> None:
        link = self.tmpdir / "cache-link"
        link.symlink_to(SHARED_GOCACHE)
        cases: tuple[tuple[str, str], ...] = (
            ("a link to the shared cache", str(link)),
            ("a user's whole directory", SCRATCH),
            ("a path through ..", f"{SCRATCH}/../no-such-user-go-shim-test/gocache"),
            ("a relative path", "gocache"),
            ("no cache", "off"),
        )
        for case, gocache in cases:
            with self.subTest(case=case):
                self.assert_private(self.go("clean", "-cache", GOCACHE=gocache), ["clean", "-cache"],
                                    {"GOCACHE": gocache})

    def test_modcache_gets_an_empty_private_gomodcache_too(self) -> None:
        both = {"GOCACHE": SHARED_GOCACHE, "GOMODCACHE": SHARED_GOMODCACHE}
        self.assert_private(self.go("clean", "-modcache", GO_STUB_FILL="1"), ["clean", "-modcache"], both)
        relative = {"GOCACHE": SHARED_GOCACHE, "GOMODCACHE": "mod"}
        self.assert_private(self.go("clean", "-modcache", GOMODCACHE="mod"), ["clean", "-modcache"], relative)

    def test_when_go_env_fails_both_caches_are_private(self) -> None:
        both = {"GOCACHE": SHARED_GOCACHE, "GOMODCACHE": SHARED_GOMODCACHE}
        self.assert_private(self.go("clean", GO_STUB_ENV_FAIL="1"), ["clean"], both,
                            shown="GOCACHE (go env failed) and GOMODCACHE (go env failed)")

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
                     ["test", "-run", "TestClean|TestCache$", "-count=1", "./pkg", "-args", "-cache", "line\nbreak"]):
            with self.subTest(args=args):
                self.assert_unchanged(self.go(*args, GOTOOLCHAIN="go1.26.10"), args)
                self.assertFalse(Path(f"{self.log}.goenv").exists(), "a command other than clean asked go env")

    def test_runs_the_first_go_past_its_own_path_entry(self) -> None:
        write_executable(self.root / "before" / "go", STUB.replace("LABEL", "before"))
        result = self.go("version", PATH=f"{self.root / 'before'}:{SHIMS}:{self.root / 'after'}:/usr/bin:/bin")
        self.assert_unchanged(result, ["version"])

    def test_a_wrapper_that_hands_the_call_back_passes_it_to_the_next_go(self) -> None:
        # The wrapper past the shim finds the shim again, first on PATH; without the shim's mark the two exec each other
        # until the timeout kills them. A clean runs go twice, `go env` and go clean as a child, and each carries the
        # mark.
        write_executable(self.root / "wrapper" / "go", HAND_BACK)
        path = f"{SHIMS}:{self.root / 'wrapper'}:{self.root / 'after'}:/usr/bin:/bin"
        wrapper_log = self.root / "go.log.wrapper"
        self.assert_unchanged(self.go("build", "./...", PATH=path), ["build", "./..."])
        self.assertEqual(wrapper_log.read_text(encoding="utf-8"), "wrapper ran\n")
        wrapper_log.unlink()
        self.assert_private(self.go("clean", "-cache", PATH=path), ["clean", "-cache"], {"GOCACHE": SHARED_GOCACHE})
        self.assertEqual(wrapper_log.read_text(encoding="utf-8"), "wrapper ran\nwrapper ran\n")


def real_go() -> Path | None:
    """The go binary of the toolchain that the first go on PATH past shims/ runs, past any wrapper of it."""
    shims = SHIMS.resolve()
    path = os.pathsep.join(d for d in os.environ.get("PATH", "").split(os.pathsep) if d and Path(d).resolve() != shims)
    found = shutil.which("go", path=path)
    if found is None:
        return None
    env = {**base_environment("GOROOT", "GOFLAGS", "GOENV"), "PATH": path, "GOTOOLCHAIN": "local"}
    done = subprocess.run([found, "env", "GOROOT"], capture_output=True, text=True, env=env, timeout=120, check=False)
    binary = Path(done.stdout.strip()) / "bin" / "go"
    return binary if done.returncode == 0 and os.access(binary, os.X_OK) else None


class GoRootGoEnvWithTheRealGo(BoundedTestCase):
    """The real go reads $GOROOT/go.env, and the shim asks it: a cache or GOFLAGS that only a toolchain's go.env names
    still gets the clean a private cache. The go.env is in a GOROOT of the case's own, which `go clean` and `go env`
    accept. A link to a shared path stands in for the shared cache, which resolves to a path no test can make."""

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.goroot: Path
        self.cache_link: Path
        self.modcache_link: Path
        self.env: dict[str, str]

    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        real = real_go()
        if real is None:
            raise unittest.SkipTest("no go on PATH past shims/")
        (self.root / "bin").mkdir()
        (self.root / "bin" / "go").symlink_to(real)
        self.goroot = self.root / "goroot"
        self.goroot.mkdir()
        self.cache_link = self.root / "gocache-link"
        self.cache_link.symlink_to(SHARED_GOCACHE)
        self.modcache_link = self.root / "gomodcache-link"
        self.modcache_link.symlink_to(SHARED_GOMODCACHE)
        self.env = {
            "PATH": f"{SHIMS}:{self.root / 'bin'}:/usr/bin:/bin",
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "LANG": "C.UTF-8",
            "GOROOT": str(self.goroot),
            "GOTOOLCHAIN": "local",
            "GOENV": "off",
            "GOCACHE": str(self.root / "private-gocache"),
            "GOMODCACHE": str(self.root / "private-gomodcache"),
        }

    def test_each_setting_goroot_go_env_holds_gets_a_private_cache(self) -> None:
        # Each case: the go.env line, the arguments, the variable the environment leaves unset, and what the notice
        # names.
        cases: tuple[tuple[str, list[str], str | None, str], ...] = (
            ("GOFLAGS=-cache", ["clean"], None, f"GOCACHE={self.cache_link}"),
            (f"GOCACHE={self.cache_link}", ["clean", "-cache"], "GOCACHE", f"GOCACHE={self.cache_link}"),
            (f"GOMODCACHE={self.modcache_link}", ["clean", "-modcache"], "GOMODCACHE",
             f"GOMODCACHE={self.modcache_link}"),
        )
        for line, args, unset, shown in cases:
            with self.subTest(line=line):
                (self.goroot / "go.env").write_text(f"{line}\n", encoding="utf-8")
                env = {**self.env, "GOCACHE": str(self.cache_link)} if unset is None else dict(self.env)
                env.pop(unset or "", None)
                result = self.launch(["go", *args], cwd=self.root, env=env, timeout=120)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(shown, result.stderr)
                self.assertIn(NOTICE[0], result.stderr)
                self.assertEqual(sorted(p.name for p in self.tmpdir.iterdir()), [], "a private cache was left behind")


if __name__ == "__main__":
    unittest.main()
