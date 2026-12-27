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

Technique: for each of the six, stubs of the real tool in `first/` and `second/` that print their name and arguments,
a directory of links to the shims (`links/`), and a stand-in that logs each pass and runs the shim as its child,
through the link or by the shim's own path. The stand-in fails on its second pass, so a lookup that takes it fails
the case at once; behind that, each case runs in a cgroup of its own under a task limit and a timeout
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
# A lookup that loops adds a waiting process on each pass and reaches this limit within seconds; one pass of a shim's
# lookup needs a handful of tasks.
TASK_LIMIT = 128
TIMEOUT = 30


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
        for tool in TOOLS:
            for stub in (self.first, self.second):
                _ = write_executable(stub / tool, f'#!/bin/sh\nprintf "%s {tool} %s\\n" {stub.name} "$*"\n')
            (self.links / tool).symlink_to(SHIMS / tool)

    def run_tool(self, argv0: Path | str, tool: str, path: Sequence[Path | str], *, cwd: Path | None = None,
                 system: bool = True) -> subprocess.CompletedProcess[str]:
        """ARGV0 with TOOL's arguments, in CWD (the scratch root when None), with PATH, then the system's dirs unless
        SYSTEM is false. An empty entry stays empty: the current directory, to the shell."""
        env = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "PATH": os.pathsep.join(map(str, [*path, *(["/usr/bin", "/bin"] if system else [])])),
            "DOTFILES_DIR": str(self.root / "dotfiles"),
            "MISE_DATA_DIR": str(self.root / "mise"),
            "AGENTBOX_IDENTITY_FILE": str(self.root / "no-box-identity"),
        }
        return self.launch([str(argv0), *TOOLS[tool]], cwd=cwd or self.root, env=env, timeout=TIMEOUT)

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

    def utilities(self) -> Path:
        """A dir holding only the utilities the shims and the stand-in call, so a PATH of it alone holds no tool; and a
        stub of the Cloud SDK's bq under HOME, where shims/bq looks past PATH."""
        tools = self.root / "tools"
        tools.mkdir()
        for name in ("readlink", "dirname", "basename", "wc"):
            found = shutil.which(name, path="/usr/bin:/bin")
            assert found is not None, name
            (tools / name).symlink_to(found)
        _ = write_executable(self.home / ".gcloud/google-cloud-sdk/bin/bq", '#!/bin/sh\nprintf "sdk bq %s\\n" "$*"\n')
        return tools

    def assert_found_no_tool(self, result: subprocess.CompletedProcess[str], tool: str) -> None:
        """TOOL's shim found no tool on PATH past its own entry: it failed, or bq ran the Cloud SDK stub."""
        if tool == "bq":
            self.assertEqual((result.returncode, result.stdout), (0, "sdk bq version\n"), result.stderr)
        else:
            self.assertEqual(result.returncode, 1 if tool == "systemd-run" else 127, result.stderr)
            self.assertIn(f"shims/{tool}: no real {tool} on PATH", result.stderr)

    def assert_runs(self, stub: Path, result: subprocess.CompletedProcess[str], tool: str, note: str = "") -> None:
        self.assertEqual((result.returncode, result.stdout), (0, f"{stub.name} {tool} {' '.join(TOOLS[tool])}\n"),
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
