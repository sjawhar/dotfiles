#!/usr/bin/env python3
"""shims/codegraph runs the host's copy of a Legion worker release, and never in an agent box (dispatch://INFRA-6812).

On a host, installers/codegraph-base.sh puts the /opt/codegraph of a pinned legion-worker image under
~/.local/share/codegraph-base/<digest>/codegraph/ and points ~/.local/share/codegraph-base/current at <digest>. Its
bin/codegraph is the Legion launcher, which starts a listed checkout's first index from a base instead of a full build.
The shim runs the launcher of the digest that current names when the call starts, with CODEGRAPH_BASES_STORE on the
checkouts' own disk (~/.cache/codegraph-shared, or the caller's value). Both paths are under HOME whatever
XDG_DATA_HOME or XDG_CACHE_HOME say: every host session finds the one copy, and the store stays beside ~/src.
AgentBoxes are not consumers (spec R31): in a box (AGENTBOX_BOX, or the image's /etc/agentbox-identity) the shim runs
the next codegraph on PATH, the box image's, even where the host's copy is there. So is it where the host has no copy.

Technique: the real shim, through BoundedTestCase.launch, with a HOME of the test's own. The host's copy and the next
codegraph on PATH are stand-ins that print which one ran, their arguments and the store they were given.
AGENTBOX_IDENTITY_FILE names a file that exists for a box and one that does not for a host, as in
test_systemd_run_box.py.
"""

from __future__ import annotations

from pathlib import Path
from typing import cast, override

from bounded_launch import BoundedTestCase, write_executable

SHIMS = Path(__file__).resolve().parents[1]


def stand_in(label: str) -> str:
    return (f'#!/bin/bash\nprintf "%s\\n" "RAN={label}" "ARGS=$*" '
            '"STORE=${CODEGRAPH_BASES_STORE-<unset>}" "SELF=$0"\n')


DIGEST = "c" * 64


class CodegraphShim(BoundedTestCase):
    release: Path = Path()
    image_bin: Path = Path()
    box_marker: Path = Path()
    env: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        data = self.home / ".local" / "share" / "codegraph-base"
        self.release = data / DIGEST / "codegraph" / "bin" / "codegraph"
        self.image_bin = self.root / "opt-codegraph-bin"
        _ = write_executable(self.image_bin / "codegraph", stand_in("next-on-path"))
        self.box_marker = self.root / "agentbox-identity"
        _ = self.box_marker.write_text("agentbox\n", encoding="utf-8")
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{SHIMS}:{self.image_bin}:/usr/bin:/bin",
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "AGENTBOX_IDENTITY_FILE": str(self.root / "no-agentbox-identity"),
        }

    def install_release(self) -> None:
        """The installer's layout: the copy under its digest, and current, a relative link to the digest."""
        _ = write_executable(self.release, stand_in("host-release"))
        current = self.release.parents[2].parent / "current"
        if not current.is_symlink():
            current.symlink_to(DIGEST)

    def run_shim(self, *args: str, **env: str) -> tuple[int, dict[str, str], str]:
        result = self.launch(["codegraph", *args], cwd=self.root, env={**self.env, **env})
        stdout, stderr = cast(str, result.stdout), cast(str, result.stderr)
        lines = dict(line.split("=", 1) for line in stdout.splitlines() if "=" in line)
        return result.returncode, lines, stderr

    def test_on_the_host_the_installed_release_runs_with_the_store_beside_the_checkouts(self) -> None:
        self.install_release()
        rc, out, err = self.run_shim("init", "--yes", str(self.root))
        self.assertEqual(rc, 0, err)
        self.assertEqual(out["RAN"], "host-release", err)
        self.assertEqual(out["ARGS"], f"init --yes {self.root}")
        self.assertEqual(out["STORE"], f"{self.home}/.cache/codegraph-shared")

    def test_the_store_is_under_home_whatever_xdg_cache_home_says_and_a_callers_store_is_kept(self) -> None:
        """A session whose XDG_CACHE_HOME is on another disk (a scratch cache) keeps the store beside ~/src."""
        self.install_release()
        _, out, err = self.run_shim("status", XDG_CACHE_HOME=str(self.root / "cache"))
        self.assertEqual((out["RAN"], out["STORE"]), ("host-release", f"{self.home}/.cache/codegraph-shared"), err)
        _, out, err = self.run_shim("status", CODEGRAPH_BASES_STORE="/elsewhere/store")
        self.assertEqual((out["RAN"], out["STORE"]), ("host-release", "/elsewhere/store"), err)

    def test_the_release_is_found_under_home_whatever_xdg_data_home_says(self) -> None:
        """A pane whose XDG_DATA_HOME points elsewhere runs the copy the installer made under HOME."""
        self.install_release()
        data = self.root / "data"
        _ = write_executable(data / "codegraph-base" / "current" / "codegraph" / "bin" / "codegraph",
                             stand_in("xdg-release"))
        _, out, err = self.run_shim("status", XDG_DATA_HOME=str(data))
        self.assertEqual(out["RAN"], "host-release", err)

    def test_the_launcher_runs_from_its_digest_so_a_move_of_current_cannot_mix_two_releases(self) -> None:
        """The Legion launcher finds CodeGraph's CLI and codegraph-base beside itself, by the path it was run as. Run
        through current, a move of current during the call would send it to another release's files."""
        self.install_release()
        rc, out, err = self.run_shim("status")
        self.assertEqual((rc, out["RAN"], out["SELF"]), (0, "host-release", str(self.release)), err)

    def test_a_host_without_the_release_runs_the_next_codegraph_on_path_as_before(self) -> None:
        rc, out, err = self.run_shim("--version")
        self.assertEqual((rc, out["RAN"], out["ARGS"], out["STORE"]), (0, "next-on-path", "--version", "<unset>"), err)

    def test_in_an_agent_box_the_hosts_release_never_runs(self) -> None:
        """The AgentBox exclusion (R31). The host's copy is in place under the same HOME, which a box that binds it
        would see; the box marker alone, or AGENTBOX_BOX alone, sends every call to the box image's codegraph, with no
        store set. Without the box check this case runs the host's copy and fails."""
        self.install_release()
        control_rc, control, control_err = self.run_shim("init")
        self.assertEqual((control_rc, control["RAN"]), (0, "host-release"), control_err)
        for box in ({"AGENTBOX_IDENTITY_FILE": str(self.box_marker)}, {"AGENTBOX_BOX": "agentbox-0123456789ab"}):
            for args in (("init", "--yes", str(self.root)), ("index",), ("query", "main"), ("--version",)):
                with self.subTest(box=box, args=args):
                    rc, out, err = self.run_shim(*args, **box)
                    self.assertEqual((rc, out["RAN"], out["ARGS"], out["STORE"]),
                                     (0, "next-on-path", " ".join(args), "<unset>"), err)

    def test_another_copy_of_this_shim_later_on_path_is_passed_over(self) -> None:
        """A box has the image's copy of the dotfiles shims (/opt/sami/dotfiles/shims) as well as the bound one; the
        shim runs the first codegraph on PATH that is not a shim, not the next shim."""
        copy = self.root / "other-dotfiles" / "shims"
        copy.mkdir(parents=True)
        (copy / "codegraph").symlink_to(SHIMS / "codegraph")
        rc, out, err = self.run_shim("status", PATH=f"{SHIMS}:{copy}:{self.image_bin}:/usr/bin:/bin",
                                     AGENTBOX_BOX="agentbox-0123456789ab")
        self.assertEqual((rc, out["RAN"]), (0, "next-on-path"), err)

    def test_no_codegraph_past_the_shim_is_exit_127(self) -> None:
        rc, out, err = self.run_shim("status", PATH=f"{SHIMS}:/usr/bin:/bin")
        self.assertEqual((rc, out), (127, {}), err)
        self.assertIn("no codegraph on PATH past this shim", err)
