#!/usr/bin/env python3
"""shims/go never lets `go clean` clear a cache every session on the box shares: a clean runs with GOFLAGS, GOCACHE and
GOMODCACHE set, GOCACHE to the value go names when that is private and else to a new empty directory, GOMODCACHE the
same way when the clean's words can name -modcache and else to the value go names, and every other call runs the real
go unchanged.

On sami-devbox on 2026-12-17 a subagent ran `GOTOOLCHAIN=go1.26.10 go clean -cache` to time a cold compile. That
emptied the box's shared GOCACHE, and other sessions' running `go test` builds failed.

Technique: a stub go past shims/ on PATH that reads its settings as go does: the environment when not empty, else the
user's env file, else $GOROOT/go.env, where $GOROOT is the one of a toolchain it switches to when GOTOOLCHAIN allows
and the -C directory's go.mod asks. Asked `go env`, it names GOCACHE, GOMODCACHE and GOFLAGS. Any other call records
its arguments, the caches and GOFLAGS it would act on, and how many entries each cache held, and can exit with a chosen
status. The shared caches are paths under /mnt/scratch/<user> and /mnt/nvme/<user> for a user name no machine has: the
shim only reads the names, so a stub clean that records a shared cache with a flag that clears it would have cleared it.
GoRootGoEnvWithTheRealGo runs the real go where one is on PATH. Each case runs under BoundedTestCase.launch with an
environment built from nothing.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
import unittest
from pathlib import Path

from bounded_launch import BoundedTestCase, base_environment, write_executable

SHIMS = Path(__file__).resolve().parents[1]
GO = SHIMS / "go"
SCRATCH = "/mnt/scratch/no-such-user-go-shim-test"
NVME = "/mnt/nvme/no-such-user-go-shim-test"
SHARED_GOCACHE = f"{SCRATCH}/gocache"
SHARED_GOMODCACHE = f"{NVME}/gomodcache"
BOTH = {"GOCACHE": SHARED_GOCACHE, "GOMODCACHE": SHARED_GOMODCACHE}
BUILD = {"GOCACHE": SHARED_GOCACHE}
GO_ENV_CALL = ["env", "-json=false", "-u=false", "-w=false", "-changed=false", "GOCACHE", "GOMODCACHE", "GOFLAGS"]
STUB = r"""#!/bin/bash
env_file=${GOENV:-${XDG_CONFIG_HOME:-$HOME/.config}/go/env}
args=("$@")
# The toolchain switch: a -C directory (anywhere in the arguments) whose go.mod names a toolchain, when GOTOOLCHAIN
# is not local, runs the toolchain at GO_STUB_SWITCHED_GOROOT, whose go.env applies.
dir=.
for ((n = 0; n < ${#args[@]}; n++)); do
    case "${args[n]}" in -C | --C) dir=${args[n + 1]-} ;; -C=* | --C=*) dir=${args[n]#*=} ;; esac
done
if [[ ${GOTOOLCHAIN-} != local && -f $dir/go.mod ]] && grep -q '^toolchain ' "$dir/go.mod"; then
    GOROOT=$GO_STUB_SWITCHED_GOROOT
fi
# setting NAME: NAME as go reads it: the environment when it is not empty, else the last line naming it in the user's
# env file (GOENV's, unless off), else in $GOROOT/go.env.
setting() {
    local value="${!1-}" file line
    for file in "$env_file" "${GOROOT:+$GOROOT/go.env}"; do
        [[ -z $value && $file != off && -f $file ]] || continue
        while IFS= read -r line; do [[ $line != "$1="* ]] || value=${line#*=}; done < "$file"
    done
    printf '%s' "$value"
}
i=0
case "${args[0]-}" in -C | --C) i=2 ;; -C=* | --C=*) i=1 ;; esac
[[ "${args[i]-}" != -- ]] || i=$((i + 1))
# go's GOFLAGS words, its quotes taken off, as each command reads them first; go refuses a word that is no flag.
goflags=()
for word in $(setting GOFLAGS); do
    word=${word#[\'\"]} word=${word%[\'\"]}
    [[ $word == -* ]] || { printf 'go: parsing $GOFLAGS: non-flag "%s"\n' "$word" >&2; exit 1; }
    goflags+=("$word")
done
if [[ "${args[i]-}" == env ]]; then
    printf '%s\0' "GOTOOLCHAIN=${GOTOOLCHAIN-}" "$@" > "$GO_LOG.goenv"
    [[ -z ${GO_STUB_ENV_FAIL:-} ]] || exit 1
    [[ -z ${GO_STUB_ENV_SLEEP:-} ]] || exec sleep "$GO_STUB_ENV_SLEEP"
    # go env's flags: GOFLAGS's first, then the command line's, which win; a go without a flag refuses it.
    json=false unset=false names=()
    for word in ${goflags[@]+"${goflags[@]}"} "${args[@]:i+1}"; do
        if [[ -n ${GO_STUB_ENV_UNKNOWN:-} && $word == "$GO_STUB_ENV_UNKNOWN" ]]; then
            printf 'flag provided but not defined: %s\n' "${word%%=*}" >&2
            exit 2
        fi
        case $word in
            -json | -json=true) json=true ;;
            -json=false) json=false ;;
            -u | -u=true) unset=true ;;
            -u=false) unset=false ;;
            -w=false | -changed=false) ;;
            -*) ;;
            *) names+=("$word") ;;
        esac
    done
    if $unset; then
        for name in "${names[@]}"; do sed -i "/^$name=/d" "$env_file"; done
        exit 0
    fi
    if $json; then
        printf '{\n'
        for name in "${names[@]}"; do printf '\t"%s": "%s",\n' "$name" "$(setting "$name")"; done
        printf '}\n'
        exit 0
    fi
    for name in "${names[@]}"; do setting "$name"; echo; done
    # Another process rewrites the env file once go has answered.
    if [[ -n ${GO_STUB_THEN_ENV_FILE+set} ]]; then
        mkdir -p "${env_file%/*}" && printf '%s\n' "$GO_STUB_THEN_ENV_FILE" > "$env_file"
    fi
    exit 0
fi
printf '%s\0' LABEL "$@" > "$GO_LOG"
{
    printf 'GOCACHE=%s\n' "$(setting GOCACHE)"
    printf 'GOMODCACHE=%s\n' "$(setting GOMODCACHE)"
    printf 'GOTOOLCHAIN=%s\n' "${GOTOOLCHAIN-}"
    flags=$(setting GOFLAGS)
    printf 'GOFLAGS=%s\n' "${flags//$'\n'/\\n}"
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
            **BOTH,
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
        """The GOTOOLCHAIN and the arguments of the shim's `go env` call."""
        return Path(f"{self.log}.goenv").read_text(encoding="utf-8").split("\0")[:-1]

    def seen(self) -> dict[str, str]:
        """What the stub's clean saw: the caches, GOTOOLCHAIN and GOFLAGS it would act on, and NAME_ENTRIES for each
        cache that existed."""
        seen: dict[str, str] = {}
        for line in Path(f"{self.log}.env").read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            seen[key] = value
        return seen

    def assert_private(self, result: subprocess.CompletedProcess[str], args: list[str], shared: dict[str, str],
                       status: int = 0, *, kept: dict[str, str] | None = None, shown: str | None = None) -> None:
        """The call ran with ARGS and exited STATUS, each cache SHARED names replaced by a new empty directory that is
        gone afterwards, each cache KEPT names as given, and the one notice naming the shared caches (SHOWN, when given)
        on stderr."""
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
            self.assertEqual(seen[name], (kept or {}).get(name, self.env[name]), f"the clean's {name}")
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

    def private_caches(self) -> dict[str, str]:
        return {"GOCACHE": str(self.tmpdir / "tmp.Ab3dE5fG7h"), "GOMODCACHE": str(self.tmpdir / "tmp.Mo4dCa5hEx")}

    def test_every_clean_gets_empty_private_caches_in_place_of_shared_ones(self) -> None:
        # Each case: what it shows, the arguments, and the environment it adds.
        cases: tuple[tuple[str, list[str], dict[str, str]], ...] = (
            ("plain", ["clean"], {}),
            ("a package clean", ["clean", "-i", "-r", "-x", "./..."], {}),
            ("-cache", ["clean", "-cache"], {}),
            ("--cache", ["clean", "--cache"], {}),
            ("-fuzzcache", ["clean", "-fuzzcache"], {}),
            ("-testcache", ["clean", "-testcache"], {}),
            ("-modcache", ["clean", "-modcache"], {"GO_STUB_FILL": "1"}),
            ("a later -cache=false is the value of -tags", ["clean", "-cache", "-tags", "-cache=false"], {}),
            ("GOFLAGS quoted as go reads it", ["clean"], {"GOFLAGS": "'-cache'"}),
            ("GOFLAGS split by a newline", ["clean"], {"GOFLAGS": "-x\n-cache"}),
            ("GOTOOLCHAIN", ["clean", "-cache"], {"GOTOOLCHAIN": "go1.26.10"}),
        )
        for case, args, extra in cases:
            with self.subTest(case=case):
                words = " ".join([*args, extra.get("GOFLAGS", "")]).lower()
                self.assert_private(self.go(*args, **extra), args, BOTH if "modcache" in words else BUILD)
                self.assertEqual(self.seen()["GOTOOLCHAIN"], extra.get("GOTOOLCHAIN", ""))
                self.assertEqual(self.seen()["GOFLAGS"], extra.get("GOFLAGS", " ").replace("\n", "\\n"))
                self.assertEqual(self.asked(), ["GOTOOLCHAIN=local", *GO_ENV_CALL])

    def test_go_env_is_asked_in_the_calls_own_directory(self) -> None:
        for prefix in (["-C", "/"], ["--C", "/"], ["-C=/"], ["--C=/", "--"], ["--"]):
            with self.subTest(prefix=prefix):
                args = [*prefix, "clean", "-cache"]
                self.assert_private(self.go(*args), args, BUILD)
                self.assertEqual(self.asked(), ["GOTOOLCHAIN=local", *prefix, *GO_ENV_CALL])

    def test_a_setting_only_goroot_go_env_holds_still_gets_private_caches(self) -> None:
        # A toolchain's $GOROOT/go.env is read by go and shown nowhere in the environment. Each case: what it shows,
        # the go.env line, the arguments, and the environment it changes.
        goroot = self.root / "goroot"
        goroot.mkdir()
        cases: tuple[tuple[str, str, list[str], dict[str, str | None], dict[str, str]], ...] = (
            ("GOFLAGS", "GOFLAGS=-cache", ["clean"], {}, BUILD),
            ("GOCACHE", f"GOCACHE={SHARED_GOCACHE}", ["clean", "-cache"], {"GOCACHE": None}, BUILD),
            ("GOMODCACHE", f"GOMODCACHE={SHARED_GOMODCACHE}", ["clean", "-modcache"], {"GOMODCACHE": None}, BOTH),
            ("GOFLAGS naming -modcache", "GOFLAGS=-modcache", ["clean"], {}, BOTH),
        )
        for case, line, args, extra, shared in cases:
            with self.subTest(case=case):
                (goroot / "go.env").write_text(f"GOPROXY=https://proxy.golang.org,direct\n{line}\n", encoding="utf-8")
                self.assert_private(self.go(*args, GOROOT=str(goroot), **extra), args, shared)

    def test_a_toolchain_the_clean_switches_to_cannot_bring_its_own_settings(self) -> None:
        # `go clean -C dir` reads dir's go.mod only when the clean runs, so `go env` cannot see the toolchain it
        # switches to, whose go.env here names -cache and the shared caches.
        target = self.root / "module"
        target.mkdir()
        (target / "go.mod").write_text("module example.com/m\n\ngo 1.27\n\ntoolchain go1.27.3\n", encoding="utf-8")
        switched = self.root / "switched-goroot"
        switched.mkdir()
        (switched / "go.env").write_text(
            f"GOFLAGS=-cache\nGOCACHE={SHARED_GOCACHE}\nGOMODCACHE={SHARED_GOMODCACHE}\n", encoding="utf-8")
        private = self.private_caches()
        for case, extra in (("shared caches in the environment", {}), ("private caches in the environment", private)):
            with self.subTest(case=case):
                args = ["clean", "-C", str(target)]
                result = self.go(*args, GOTOOLCHAIN="auto", GO_STUB_SWITCHED_GOROOT=str(switched), **extra)
                if extra:
                    self.assert_unchanged(result, args, **private)
                else:
                    self.assert_private(result, args, BUILD)
                self.assertEqual(self.seen()["GOFLAGS"], " ", "the switched toolchain's GOFLAGS reached the clean")

    def test_a_file_that_changes_after_go_env_cannot_reach_the_clean(self) -> None:
        # go env answers from the files as they are; another process rewrites the user's env file before go clean
        # runs. The clean gets exactly what was checked.
        private = self.private_caches()
        env_file = self.xdg / "go" / "env"
        env_file.parent.mkdir()
        with self.subTest(case="GOCACHE switched to the shared cache"):
            env_file.write_text(f"GOCACHE={private['GOCACHE']}\n", encoding="utf-8")
            result = self.go("clean", "-cache", GOCACHE=None, GOMODCACHE=private["GOMODCACHE"],
                             GO_STUB_THEN_ENV_FILE=f"GOCACHE={SHARED_GOCACHE}")
            self.assert_unchanged(result, ["clean", "-cache"], **private)
        for flag in ("-cache", "-modcache"):
            with self.subTest(case=f"GOFLAGS gaining {flag}"):
                env_file.write_text("GOPRIVATE=example.com\n", encoding="utf-8")
                result = self.go("clean", GO_STUB_THEN_ENV_FILE=f"GOFLAGS={flag}")
                # The module cache stays the shared one: with GOFLAGS set, go cannot see -modcache.
                self.assert_private(result, ["clean"], BUILD)
                self.assertEqual(self.seen()["GOFLAGS"], " ", "the clean read GOFLAGS from the rewritten file")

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
        with self.subTest(case="a relative GOMODCACHE"):
            self.assert_private(self.go("clean", "-modcache", GOMODCACHE="mod"), ["clean", "-modcache"],
                                {"GOCACHE": SHARED_GOCACHE, "GOMODCACHE": "mod"})

    def test_go_envs_own_flags_in_goflags_change_nothing(self) -> None:
        # go env obeys GOFLAGS as every command does: -u would unset the settings it names in the env file, and -json
        # would print JSON. The question names those flags false on its command line, which beats GOFLAGS, and the
        # clean ends as go's own does.
        private = self.private_caches()
        env_file = self.xdg / "go" / "env"
        env_file.parent.mkdir()
        content = f"GOCACHE={private['GOCACHE']}\nGOMODCACHE={private['GOMODCACHE']}\nGOPRIVATE=example.com\n"
        env_file.write_text(content, encoding="utf-8")
        with self.subTest(goflags="-u"):
            result = self.go("clean", "-cache", GOCACHE=None, GOMODCACHE=None, GOFLAGS="-u")
            self.assertEqual(env_file.read_text(encoding="utf-8"), content, "the question unset the env file's settings")
            self.assert_unchanged(result, ["clean", "-cache"], **private)
            self.assertEqual(self.seen()["GOFLAGS"], "-u")
        with self.subTest(goflags="-json"):
            result = self.go("clean", "-cache", GOFLAGS="-json")
            self.assert_private(result, ["clean", "-cache"], BUILD)
            self.assertEqual(self.seen()["GOFLAGS"], "-json")

    def test_a_go_without_one_of_the_questions_flags_gets_private_caches(self) -> None:
        self.assert_private(self.go("clean", GO_STUB_ENV_UNKNOWN="-changed=false"), ["clean"], BOTH,
                            shown="GOCACHE (no answer from go env) and GOMODCACHE (no answer from go env)")

    def test_when_go_env_fails_both_caches_are_private(self) -> None:
        self.assert_private(self.go("clean", GO_STUB_ENV_FAIL="1"), ["clean"], BOTH,
                            shown="GOCACHE (no answer from go env) and GOMODCACHE (no answer from go env)")

    def test_when_go_env_does_not_answer_in_10_s_both_caches_are_private(self) -> None:
        started = time.monotonic()
        result = self.go("clean", "-cache", GO_STUB_ENV_SLEEP="40")
        self.assertLess(time.monotonic() - started, 25, "the shim waited past its 10 s for go env")
        self.assert_private(result, ["clean", "-cache"], BOTH,
                            shown="GOCACHE (no answer from go env) and GOMODCACHE (no answer from go env)")

    def test_a_dry_run_and_a_failure_keep_gos_status(self) -> None:
        self.assert_private(self.go("clean", "-n", "-cache"), ["clean", "-n", "-cache"], BUILD)
        self.assert_private(self.go("clean", "-cache", GO_EXIT="3"), ["clean", "-cache"], BUILD, status=3)

    def test_a_signal_for_the_shim_ends_go_and_removes_the_private_cache(self) -> None:
        result = self.go("clean", "-cache", GO_STUB_TERM_PARENT="1")
        self.assertEqual(result.returncode, 128 + 15, result.stderr)
        given = self.seen()["GOCACHE"]
        self.assertNotEqual(given, SHARED_GOCACHE)
        self.assertFalse(Path(given).exists(), f"the private GOCACHE {given} was left behind")

    def test_private_caches_are_cleaned_for_real(self) -> None:
        private = self.private_caches()
        self.assert_unchanged(self.go("clean", "-cache", "-modcache", **private), ["clean", "-cache", "-modcache"],
                              **private)
        # On the box TMPDIR is on scratch (a session's <scratch>/session-tmp/<pid>-<suffix>), so $(mktemp -d) is too.
        tmpdir = f"{SCRATCH}/session-tmp/4242-AbCdEfGh"
        on_scratch = {"GOCACHE": f"{tmpdir}/tmp.Ab3dE5fG7h", "GOMODCACHE": f"{tmpdir}/tmp.Mo4dCa5hEx"}
        self.assert_unchanged(self.go("clean", "-cache", TMPDIR=tmpdir, **on_scratch), ["clean", "-cache"],
                              **on_scratch)
        # A private build cache with a shared module cache and no word naming -modcache: nothing is replaced.
        self.assert_unchanged(self.go("clean", "-cache", GOCACHE=private["GOCACHE"]), ["clean", "-cache"],
                              GOCACHE=private["GOCACHE"])

    def test_a_package_clean_keeps_the_shared_module_cache(self) -> None:
        # With GOFLAGS set, nothing can add -modcache after go env answered, so the clean keeps the module cache it
        # has and fetches no module.
        for args in (["clean", "./..."], ["clean", "-i", "-r", "-x", "./..."]):
            with self.subTest(args=args):
                self.assert_private(self.go(*args), args, BUILD, kept={"GOMODCACHE": SHARED_GOMODCACHE})
                self.assertEqual(self.seen()["GOFLAGS"], " ")

    def test_a_tmpdir_frees_only_what_is_below_it(self) -> None:
        # Neither TMPDIR exists, so the private caches are made under /tmp.
        tmpdir = f"{SCRATCH}/session-tmp/4242-AbCdEfGh"
        self.assert_private(self.go("clean", "-cache", GOCACHE=tmpdir, TMPDIR=tmpdir), ["clean", "-cache"],
                            {"GOCACHE": tmpdir})
        self.assert_private(self.go("clean", "-cache", TMPDIR=SCRATCH), ["clean", "-cache"], BUILD)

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
        # until the timeout kills them. A clean runs go twice, `go env` and go clean as a child.
        write_executable(self.root / "wrapper" / "go", HAND_BACK)
        path = f"{SHIMS}:{self.root / 'wrapper'}:{self.root / 'after'}:/usr/bin:/bin"
        wrapper_log = self.root / "go.log.wrapper"
        self.assert_unchanged(self.go("build", "./...", PATH=path), ["build", "./..."])
        self.assertEqual(wrapper_log.read_text(encoding="utf-8"), "wrapper ran\n")
        wrapper_log.unlink()
        self.assert_private(self.go("clean", "-cache", PATH=path), ["clean", "-cache"], BUILD)
        self.assertIn("wrapper ran\n", wrapper_log.read_text(encoding="utf-8"))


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
    """The real go reads $GOROOT/go.env, and the shim asks it: a cache that only a toolchain's go.env names still gets
    the clean a private cache, and a private cache is really cleaned. The go.env is in a GOROOT of the case's own,
    which `go clean` and `go env` accept. A link to a shared path stands in for the shared cache, which resolves to a
    path no test can make."""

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

    def test_each_cache_goroot_go_env_names_gets_a_private_one(self) -> None:
        # Each case: the go.env line, the arguments, the variable the environment leaves unset, and what the notice
        # names.
        cases: tuple[tuple[str, list[str], str, str], ...] = (
            (f"GOCACHE={self.cache_link}", ["clean", "-cache"], "GOCACHE", f"GOCACHE={self.cache_link}"),
            (f"GOMODCACHE={self.modcache_link}", ["clean", "-modcache"], "GOMODCACHE",
             f"GOMODCACHE={self.modcache_link}"),
        )
        for line, args, unset, shown in cases:
            with self.subTest(line=line):
                (self.goroot / "go.env").write_text(f"{line}\n", encoding="utf-8")
                env = {name: value for name, value in self.env.items() if name != unset}
                result = self.launch(["go", *args], cwd=self.root, env=env, timeout=120)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(shown, result.stderr)
                self.assertIn(NOTICE[0], result.stderr)
                self.assertEqual(sorted(p.name for p in self.tmpdir.iterdir()), [], "a private cache was left behind")

    def test_goflags_u_and_json_leave_the_env_file_and_the_clean_as_go_has_them(self) -> None:
        env_file = self.root / "goenv"
        content = f"GOCACHE={self.root / 'private-gocache'}\nGOPRIVATE=example.com\n"
        env_file.write_text(content, encoding="utf-8")
        for goflags in ("-u", "-json"):
            with self.subTest(goflags=goflags):
                env = {name: value for name, value in self.env.items() if name != "GOCACHE"}
                result = self.launch(["go", "clean", "-cache"], cwd=self.root,
                                     env={**env, "GOENV": str(env_file), "GOFLAGS": goflags}, timeout=120)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn(NOTICE[0], result.stderr)
                self.assertEqual(env_file.read_text(encoding="utf-8"), content, "the env file's settings changed")

    def test_a_private_cache_is_cleaned_for_real(self) -> None:
        cache = self.tmpdir / "tmp.Ab3dE5fG7h"
        (cache / "ab").mkdir(parents=True)
        (cache / "ab" / "entry-d").write_text("x", encoding="utf-8")
        result = self.launch(["go", "clean", "-cache"], cwd=self.root, env={**self.env, "GOCACHE": str(cache)},
                             timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertFalse((cache / "ab").exists(), "go clean -cache left the private cache's entries")


if __name__ == "__main__":
    unittest.main()
