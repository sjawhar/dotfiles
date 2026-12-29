#!/usr/bin/env python3
"""A shim reached through a link in a directory other than shims/ takes that directory for its own PATH entry, so a
stand-in ahead of the link is never its real tool.

On 2026-12-27 a Go test in an agent pod wrapped pulumi in a stand-in of its own: a directory first on PATH whose
`pulumi` runs, as its child, the pulumi the test had found, `/opt/sami/bin/pulumi`, a link to shims/pulumi in the pod
image's directory of links. shims/pulumi took for its own PATH entry only a directory that resolves to shims/, so it
found none, searched PATH from the top and took the stand-in for the real pulumi. Each pass left one more process
waiting for its child, until the pod held 6,215 processes. Six shims share that lookup (shims/ssh-keygen's): az, bq,
pulumi, secrets, ssh-keygen and systemd-run.

The rule each shim now follows: its own entry is the PATH entry it was run through, an empty one being the current
directory as it is to the shell; when it was run by a path outside PATH, the first entry whose tool is the shim
(through a link too); with neither, the search starts at the top. Every entry whose tool is the shim, and every empty
entry, is skipped as a candidate.

On 2026-12-28 a pod whose image held the shims from before 2026-12-27 ran that Go test and held 14,139 processes. The
rule above stops that shape, but a search from the top can still take such a stand-in: the shim run by a path outside
PATH, with no entry of its own on PATH, takes the first copy of its tool from the top, and a stand-in there that runs
the shim again by that path loops with it. So each shim exports DOTFILES_<TOOL>_SHIM ("<hops> <call> <tool>:<tool>…",
as shims/ssh-keygen says): a pass given the same call, the same arguments in the same directory, skips each tool that
call was handed to, and the pass after eight hand-offs in one chain of processes refuses with one line. shims/claude
(claude, and codex through a link to it), whose lookup is its own, carries the same guard, and the hand-back cases
run it too (GUARDED).

Technique: for each of the six, stubs of the real tool in `first/` and `second/` that print their name and arguments,
a directory of links to the shims (`links/`), and a stand-in that logs each pass and runs the shim as its child,
through the link or by the shim's own path. The stand-in fails on its second pass, so a lookup that takes it fails
the case at once; the stand-ins of the hand-back cases run the shim again until their WRAPPER_PASSES-th pass, as
their child or by exec. Behind that, each case runs in a cgroup of its own under a task limit and a timeout
(`BoundedTestCase.launch`), so a lookup that loops some other way fails too instead of forking without end. shims/
itself as the own entry is the control: the shims always recognized it. The environment is built from nothing: no
agent session, no agent box, and no dotfiles checkout or mise data dir to fall back on, so each shim hands the call to
a stub or fails.
"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import override

from bounded_launch import BoundedTestCase, write_executable

SHIMS = Path(__file__).resolve().parents[1]
# Each shim with this lookup, and arguments it hands to the real tool unchanged outside an agent session and a box.
TOOLS = {
    "az": ("version",),
    "bq": ("version",),
    "pulumi": ("version",),
    "secrets": ("--help",),
    "ssh-keygen": ("-l", "-f", "key.pub"),
    "systemd-run": ("--version",),
}
# The shims with that guard: the six, and shims/claude under both its names.
GUARDED = {**TOOLS, "claude": ("--version",), "codex": ("--version",)}
# A lookup that loops adds a waiting process on each pass and reaches this limit within seconds; one pass of a shim's
# lookup needs a handful of tasks.
TASK_LIMIT = 128
TIMEOUT = 30
# The hand-off count past which each shim refuses (its _max_hops), and the pass on which a hand-back case's stand-in
# stops itself: well past that count, so a loop the shim does not stop shows as this many passes.
MAX_HOPS = 8
WRAPPER_PASSES = 40


class OwnEntryThroughALink(BoundedTestCase):
    links: Path = Path()
    first: Path = Path()
    second: Path = Path()
    stand_in: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.task_limit = TASK_LIMIT
        self.private_home()
        self.links, self.first, self.second, self.stand_in = (
            self.root / name for name in ("links", "first", "second", "stand-in"))
        self.links.mkdir()
        for tool in GUARDED:
            for stub in (self.first, self.second):
                _ = write_executable(stub / tool, f'#!/bin/sh\nprintf "%s {tool} %s\\n" {stub.name} "$*"\n')
            (self.links / tool).symlink_to(SHIMS / tool)

    def run_tool(self, argv0: Path | str, tool: str, path: Sequence[Path | str], *, cwd: Path | None = None,
                 system: bool = True, extra: dict[str, str] | None = None, args: Sequence[str] | None = None,
                 input: str | None = None) -> subprocess.CompletedProcess[str]:
        """ARGV0 with ARGS (TOOL's arguments when None), in CWD (the scratch root when None), with PATH, then the
        system's dirs unless SYSTEM is false, the variables in EXTRA, and INPUT on stdin. An empty entry stays empty:
        the current directory, to the shell."""
        env = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "PATH": os.pathsep.join(map(str, [*path, *(["/usr/bin", "/bin"] if system else [])])),
            "DOTFILES_DIR": str(self.root / "dotfiles"),
            "MISE_DATA_DIR": str(self.root / "mise"),
            "AGENTBOX_IDENTITY_FILE": str(self.root / "no-box-identity"),
            **(extra or {}),
        }
        return self.launch([str(argv0), *(GUARDED[tool] if args is None else args)], cwd=cwd or self.root, env=env,
                           input=input, timeout=TIMEOUT)

    def write_stand_in(self, tool: str, through: Path) -> Path:
        """The stand-in for TOOL: it logs each pass, fails on its second, and runs THROUGH/TOOL as its child. Returns the
        log of its passes."""
        log = self.root / f"{tool}.passes"
        log.unlink(missing_ok=True)
        _ = write_executable(self.stand_in / tool, (
            f"#!/bin/sh\necho pass >> {shlex.quote(str(log))}\n"
            f'[ "$(wc -l < {shlex.quote(str(log))})" -le 1 ] || {{ echo "stand-in: run again" >&2; exit 97; }}\n'
            f'{shlex.quote(str(through / tool))} "$@"\n'))
        return log

    @staticmethod
    def passes(log: Path) -> int:
        return len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0

    def through_stand_in(self, tool: str, through: Path, path: Sequence[Path | str], *,
                         system: bool = True) -> tuple[subprocess.CompletedProcess[str], int]:
        """The stand-in for TOOL, run by its path with PATH, runs THROUGH/TOOL as its child. The result, and how many
        times the stand-in ran."""
        log = self.write_stand_in(tool, through)
        return self.run_tool(self.stand_in / tool, tool, path, system=system), self.passes(log)

    def through_hand_back(self, tool: str, line: str, extra: dict[str, str] | None = None, *, after: Path | None = None,
                          args: Sequence[str] | None = None,
                          input: str | None = None) -> tuple[subprocess.CompletedProcess[str], int]:
        """A stand-in for TOOL first on PATH, then AFTER (`first/` when None), that logs each pass, runs LINE (a call of
        shims/TOOL by its path, which is not on PATH) and stops itself on its WRAPPER_PASSES-th pass; run by its path,
        as a Go test's stand-in is when the test runs the tool by name, with ARGS, INPUT and the variables in EXTRA.
        The result, and how many times the stand-in ran."""
        log = self.root / f"{tool}.passes"
        log.unlink(missing_ok=True)
        _ = write_executable(self.stand_in / tool, (
            f"#!/bin/sh\necho pass >> {shlex.quote(str(log))}\n"
            f'[ "$(wc -l < {shlex.quote(str(log))})" -lt {WRAPPER_PASSES} ] || '
            f'{{ echo "stand-in: run {WRAPPER_PASSES} times" >&2; exit 97; }}\n'
            f"{line}\n"))
        result = self.run_tool(self.stand_in / tool, tool, [self.stand_in, after or self.first], extra=extra, args=args,
                               input=input)
        return result, self.passes(log)

    def utilities(self) -> Path:
        """A dir holding only the utilities the shims and the stand-in call (bash for shims/claude's `env bash`), so a
        PATH of it alone holds no tool; and a stub of the Cloud SDK's bq under HOME, where shims/bq looks past PATH."""
        tools = self.root / "tools"
        tools.mkdir()
        for name in ("bash", "readlink", "dirname", "basename", "realpath", "wc"):
            found = shutil.which(name, path="/usr/bin:/bin")
            assert found is not None, name
            (tools / name).symlink_to(found)
        _ = write_executable(self.home / ".gcloud/google-cloud-sdk/bin/bq", '#!/bin/sh\nprintf "sdk bq %s\\n" "$*"\n')
        return tools

    def assert_found_no_tool(self, result: subprocess.CompletedProcess[str], tool: str) -> None:
        """TOOL's shim found no tool on PATH past its own entry: it failed, or bq ran the Cloud SDK stub."""
        if tool == "bq":
            self.assertEqual((result.returncode, result.stdout), (0, "sdk bq version\n"), result.stderr)
        elif tool in ("claude", "codex"):
            self.assertEqual(result.returncode, 127, result.stderr)
            self.assertIn(f"no {tool} on PATH past this shim", result.stderr)
        else:
            self.assertEqual(result.returncode, 1 if tool == "systemd-run" else 127, result.stderr)
            self.assertIn(f"shims/{tool}: no real {tool} on PATH", result.stderr)

    def assert_runs(self, stub: Path, result: subprocess.CompletedProcess[str], tool: str, note: str = "") -> None:
        self.assertEqual((result.returncode, result.stdout), (0, f"{stub.name} {tool} {' '.join(GUARDED[tool])}\n"),
                         f"{note}stderr: {result.stderr[-2000:]}")

    def assert_stand_in_runs_first_once(self, path: list[Path], through: Path) -> None:
        for tool in TOOLS:
            with self.subTest(tool=tool):
                result, passes = self.through_stand_in(tool, through, path)
                self.assert_runs(self.first, result, tool, f"stand-in passes: {passes}; ")
                self.assertEqual(passes, 1, "the stand-in ran again: the shim took it for the real tool")

    def test_a_stand_in_ahead_of_a_link_to_the_shim_is_not_the_real_tool(self) -> None:
        self.assert_stand_in_runs_first_once([self.stand_in, self.links, self.first], through=self.links)

    def test_a_stand_in_ahead_of_shims_itself_is_not_the_real_tool(self) -> None:
        self.assert_stand_in_runs_first_once([self.stand_in, SHIMS, self.first], through=SHIMS)

    def test_run_by_a_path_outside_path_a_link_on_path_is_its_own_entry(self) -> None:
        self.assert_stand_in_runs_first_once([self.stand_in, self.links, self.first], through=SHIMS)

    def test_the_entry_it_was_run_through_is_its_own_and_every_other_entry_of_it_is_skipped(self) -> None:
        for path, through in (([self.stand_in, self.links, self.first, SHIMS, self.second], self.links),
                              ([self.stand_in, self.links, SHIMS, self.first], self.links),
                              ([self.stand_in, SHIMS, self.links, self.first], SHIMS),
                              # An earlier link is not its own entry when it was run through a later one.
                              ([self.links, self.stand_in, SHIMS, self.first], SHIMS)):
            with self.subTest(path=[p.name for p in path], through=through.name):
                self.assert_stand_in_runs_first_once(path, through)

    def test_with_no_tool_past_its_own_entry_the_stand_in_is_not_taken(self) -> None:
        tools = self.utilities()
        for tool in TOOLS:
            with self.subTest(tool=tool):
                result, passes = self.through_stand_in(tool, self.links, [self.stand_in, self.links, tools],
                                                       system=False)
                self.assertEqual(passes, 1, f"the stand-in ran again: {result.stderr[-2000:]}")
                self.assert_found_no_tool(result, tool)

    def test_an_empty_entry_it_was_run_through_is_its_own(self) -> None:
        # The shell takes an empty entry for the current directory: here shims/, so `tool` by name runs the shim from
        # the first entry, and the first stub past it is the real tool, not one past the later link.
        for tool in TOOLS:
            with self.subTest(tool=tool):
                result = self.run_tool(tool, tool, ["", self.first, self.links, self.second], cwd=SHIMS)
                self.assert_runs(self.first, result, tool)

    def test_a_final_empty_entry_it_was_run_through_is_its_own(self) -> None:
        # `./tool` in shims/ with PATH ending in an empty entry: that entry is its own, nothing comes past it, and the
        # stand-in past the earlier link is not taken.
        tools = self.utilities()
        for tool in TOOLS:
            with self.subTest(tool=tool):
                log = self.write_stand_in(tool, self.links)
                result = self.run_tool(f"./{tool}", tool, [self.links, self.stand_in, tools, ""], cwd=SHIMS,
                                       system=False)
                self.assertEqual(self.passes(log), 0, f"the shim took the stand-in: {result.stderr[-2000:]}")
                self.assert_found_no_tool(result, tool)

    def test_run_by_its_path_with_no_entry_of_its_own_it_takes_the_first_from_the_top(self) -> None:
        for tool in TOOLS:
            with self.subTest(tool=tool):
                self.assert_runs(self.first, self.run_tool(SHIMS / tool, tool, [self.first, self.second]), tool)

    def test_run_by_its_path_on_path_that_entry_is_its_own_not_an_earlier_link(self) -> None:
        for tool in TOOLS:
            with self.subTest(tool=tool):
                result = self.run_tool(SHIMS / tool, tool, [self.links, self.first, SHIMS, self.second])
                self.assert_runs(self.second, result, tool)

    def test_a_stand_in_that_hands_the_same_call_back_is_skipped(self) -> None:
        # Run by its path from the top, the shim takes the stand-in; the stand-in runs the shim again by that path with
        # the same arguments, as its child (the Go test's shape) or in its own pid by exec. That second pass skips the
        # stand-in and hands the call to the stub past it.
        for how, line in (("child", "{shim} \"$@\""), ("exec", "exec {shim} \"$@\"")):
            for tool in GUARDED:
                with self.subTest(how=how, tool=tool):
                    result, passes = self.through_hand_back(tool, line.format(shim=shlex.quote(str(SHIMS / tool))))
                    self.assert_runs(self.first, result, tool, f"stand-in passes: {passes}; ")
                    self.assertEqual(passes, 2, "the shim handed the call to the stand-in again")

    def test_a_stand_in_that_changes_the_call_on_each_pass_is_refused_after_eight_hand_offs(self) -> None:
        # Each pass gets one more argument, so no pass gets the call the last one handed on, and only the count of
        # hand-offs in the chain stops it: the ninth pass refuses, with one line and the shim's no-tool status.
        for tool in GUARDED:
            with self.subTest(tool=tool):
                result, passes = self.through_hand_back(tool, f'{shlex.quote(str(SHIMS / tool))} again "$@"')
                self.assertEqual(passes, MAX_HOPS + 1, f"stderr: {result.stderr[-2000:]}")
                self.assertEqual(result.returncode, 1 if tool == "systemd-run" else 127, result.stderr[-2000:])
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr[-2000:])
                self.assertIn(": refusing: ", result.stderr)
                self.assertEqual(result.stdout, "")

    def test_a_real_tool_that_runs_the_tool_again_with_other_arguments_gets_it(self) -> None:
        # A real pulumi whose program runs `pulumi stack output`, or a real systemd-run --scope that execs a command
        # that is systemd-run again: another call through the shim, as a child or in the same pid. The marker names the
        # real tool, and the pass with the other call must still hand it there.
        for how, run in (("child", ""), ("exec", "exec ")):
            nesting = self.root / f"nesting-{how}"
            for tool in GUARDED:
                _ = write_executable(nesting / tool, (
                    f'#!/bin/sh\n[ "$1" != nested ] || {{ printf "{nesting.name} {tool} %s\\n" "$*"; exit 0; }}\n'
                    f'{run}{tool} nested "$@"\n'))
                with self.subTest(how=how, tool=tool):
                    result = self.run_tool(self.links / tool, tool, [self.links, nesting])
                    self.assertEqual((result.returncode, result.stdout),
                                     (0, f"{nesting.name} {tool} nested {' '.join(GUARDED[tool])}\n"),
                                     f"stderr: {result.stderr[-2000:]}")

    def test_a_real_tool_that_runs_the_tool_again_in_another_directory_gets_it(self) -> None:
        # The same arguments from another directory (a pulumi program's command running `pulumi up` in another project)
        # are another call too.
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        nesting = self.root / "nesting-elsewhere"
        for tool in GUARDED:
            _ = write_executable(nesting / tool, (
                f'#!/bin/sh\n[ "$PWD" != {shlex.quote(str(elsewhere))} ] || '
                f'{{ printf "{nesting.name} {tool} %s\\n" "$*"; exit 0; }}\n'
                f'cd {shlex.quote(str(elsewhere))} && exec {tool} "$@"\n'))
            with self.subTest(tool=tool):
                result = self.run_tool(self.links / tool, tool, [self.links, nesting])
                self.assert_runs(nesting, result, tool)

    def test_a_marker_whose_count_is_not_a_number_is_ignored_whole(self) -> None:
        # Each marker names this very call and first/'s tool. With a count, the shim skips first/ and takes second/:
        # the control, which shows the call below is the one the shim computes. Without one, it skips nothing.
        for tool in GUARDED:
            # The bytes the shim sums: its physical working directory (`pwd -P`) and a newline, then each argument and
            # a NUL, as Popen hands them to it (os.fsencode).
            data = os.fsencode(f"{self.root.resolve()}\n") + b"".join(os.fsencode(f"{arg}\0") for arg in GUARDED[tool])
            call = subprocess.run(["cksum"], input=data, capture_output=True, check=True).stdout.decode().strip()
            variable = f"DOTFILES_{tool.upper().replace('-', '_')}_SHIM"
            for count, stub in (("0", self.second), ("x", self.first)):
                with self.subTest(tool=tool, count=count):
                    marker = f"{count} {call.replace(' ', '.')} {self.first / tool}"
                    result = self.run_tool(self.links / tool, tool, [self.links, self.first, self.second],
                                           extra={variable: marker})
                    self.assert_runs(stub, result, tool, f"{variable}={marker}; ")

    def test_with_no_cksum_the_hop_count_still_stops_a_hand_back(self) -> None:
        # A bash startup file (BASH_ENV) makes `command -p cksum` fail in each shim, so no call can be named and the
        # same call is not recognised: the count of hand-offs is what stops the stand-in.
        bash_env = write_executable(self.root / "no-cksum.bash", (
            'command() { if [ "$1" = -p ] && [ "$2" = cksum ]; then return 127; fi; builtin command "$@"; }\n'))
        for tool in GUARDED:
            with self.subTest(tool=tool):
                result, passes = self.through_hand_back(tool, f'{shlex.quote(str(SHIMS / tool))} "$@"',
                                                        extra={"BASH_ENV": str(bash_env)})
                self.assertEqual(passes, MAX_HOPS + 1, f"stderr: {result.stderr[-2000:]}")
                self.assertEqual(result.returncode, 1 if tool == "systemd-run" else 127, result.stderr[-2000:])
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr[-2000:])
                self.assertIn(": refusing: ", result.stderr)

    def test_wrappers_past_the_shim_that_hand_the_same_call_back_each_run_once(self) -> None:
        # Two wrappers past the shim's entry run the tool by name with the same arguments, and a link to the first sits
        # between them. Each pass skips every tool the call was handed to, through any path to the same file, so each
        # wrapper runs once and the call reaches the stub past them; with none, the shim fails at once.
        w1, alias, w2 = (self.root / name for name in ("w1", "alias", "w2"))
        alias.mkdir()
        tools = self.utilities()
        for tool in GUARDED:
            log = self.root / f"{tool}.wrappers"
            for wrapper in (w1, w2):
                _ = write_executable(wrapper / tool, (
                    f"#!/bin/sh\necho {wrapper.name} >> {shlex.quote(str(log))}\n"
                    f'[ "$(wc -l < {shlex.quote(str(log))})" -lt {WRAPPER_PASSES} ] || '
                    f'{{ echo "wrapper: run {WRAPPER_PASSES} times" >&2; exit 97; }}\n'
                    f'{tool} "$@"\n'))
            (alias / tool).symlink_to(w1 / tool)
            for last in (self.first, tools):
                with self.subTest(tool=tool, last=last.name):
                    log.unlink(missing_ok=True)
                    result = self.run_tool(self.links / tool, tool, [self.links, w1, alias, w2, last],
                                           system=last == self.first)
                    runs = log.read_text(encoding="utf-8").split() if log.exists() else []
                    self.assertEqual(runs, ["w1", "w2"], f"stderr: {result.stderr[-2000:]}")
                    if last == self.first:
                        self.assert_runs(self.first, result, tool)
                    else:
                        self.assert_found_no_tool(result, tool)

    def test_on_the_pass_that_skips_a_stand_in_the_call_reaches_the_tool_unchanged(self) -> None:
        # Arguments with spaces, an empty one and a newline arrive as given, stdin reaches the tool, the tool's status
        # comes back, and the shim prints nothing of its own.
        exact = self.root / "exact"
        args = ["two words", "", "line\nbreak", "--glob=*"]
        for tool in GUARDED:
            _ = write_executable(exact / tool,
                                 '#!/bin/sh\nfor arg in "$@"; do printf "[%s]\\n" "$arg"; done\ncat\nexit 23\n')
        for how, line in (("child", '{shim} "$@"'), ("exec", 'exec {shim} "$@"')):
            for tool in GUARDED:
                with self.subTest(how=how, tool=tool):
                    result, passes = self.through_hand_back(tool, line.format(shim=shlex.quote(str(SHIMS / tool))),
                                                            after=exact, args=args, input="stdin line\n")
                    self.assertEqual((result.returncode, result.stdout, result.stderr, passes),
                                     (23, "".join(f"[{arg}]\n" for arg in args) + "stdin line\n", "", 2))

    def test_a_mise_that_runs_the_tool_while_the_shim_looks_for_it_is_stopped_after_eight_hand_offs(self) -> None:
        # With no tool on PATH past their own entry, shims/az, pulumi, secrets and claude ask mise (`mise which -C /
        # <tool>`). A mise that runs the tool through the shim again before it answers starts a pass inside the lookup.
        # The count is exported before the lookup, so the ninth nested pass refuses, each lookup finds nothing, and the
        # first pass fails with the shim's own line. The fake mise stops itself at WRAPPER_PASSES nested runs.
        tools = self.utilities()
        fake = self.root / "fake-mise"
        log = self.root / "mise.depths"
        for tool in ("az", "pulumi", "secrets", "claude", "codex"):
            _ = write_executable(fake / "mise", (
                '#!/bin/sh\ndepth=$((${FAKE_MISE_DEPTH:-0} + 1)); export FAKE_MISE_DEPTH="$depth"\n'
                f'echo "$depth" >> {shlex.quote(str(log))}\n'
                f'[ "$depth" -lt {WRAPPER_PASSES} ] || exit 97\n'
                f'case " $* " in *" -C / "*) {shlex.quote(str(self.links / tool))} {shlex.join(GUARDED[tool])} '
                "> /dev/null 2>&1 ;; esac\nexit 1\n"))
            with self.subTest(tool=tool):
                log.unlink(missing_ok=True)
                result = self.run_tool(self.links / tool, tool, [self.links, fake, tools], system=False)
                depths = [int(n) for n in log.read_text(encoding="utf-8").split()] if log.exists() else []
                self.assertEqual(max(depths, default=0), MAX_HOPS, f"stderr: {result.stderr[-2000:]}")
                self.assert_found_no_tool(result, tool)
