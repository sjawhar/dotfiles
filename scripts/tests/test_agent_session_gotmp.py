#!/usr/bin/env python3
"""scripts/agent-session gives each agent session a GOTMPDIR of its own.

On 2026-11-03 at 16:20:04Z one session's cleanup, `rm -rf /mnt/nvme/sami/gotmp/go-build*`, deleted
the live build tree of another session's `go test` in the box-wide GOTMPDIR. Each session now builds
in <its AGENT_SESSION_SCRATCH>/gotmp, which session-scratch-reap removes with the scratch directory.
The box-wide value every shell inherits counts as unset; any other value a caller set wins; GOCACHE
stays shared.

Tests point AGENT_SESSION_NVME_HOME and AGENT_SESSION_SCRATCH_HOME at temporary paths, stub
the filesystem statistics and secrets wrapper, and run the launcher to read its environment.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]
SCRIPT = Path(os.environ.get("AGENT_SESSION_SCRIPT") or DOTFILES / "scripts" / "agent-session")
USER = "agent-session-gotmp-test-user"


def executable(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class AgentSessionGotmpTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="agent-session-gotmp-"))
        self.addCleanup(shutil.rmtree, self.root)
        dotfiles = self.root / "dotfiles"
        (dotfiles / "scripts").mkdir(parents=True)
        (dotfiles / "shims").mkdir()
        (dotfiles / "agent-spend").mkdir()
        executable(dotfiles / "scripts" / "agent-secrets-session", 'exec "$@"')
        if (DOTFILES / "scripts" / "agent-spend-env.sh").exists():
            shutil.copy(DOTFILES / "scripts" / "agent-spend-env.sh", dotfiles / "scripts" / "agent-spend-env.sh")
        self.nvme = self.root / "nvme" / USER
        self.nvme.mkdir(parents=True)
        self.scratch = self.root / "scratch"
        bindir = self.root / "bin"
        bindir.mkdir()
        executable(
            bindir / "stat",
            '[[ $# == 5 && $1 == -f && $2 == -c && $3 == "%a %S" && $4 == -- ]] || exit 2\n'
            'case "$5" in\n'
            '    "$AGENT_SESSION_SCRATCH_HOME") blocks=${TEST_SCRATCH_BLOCKS:-} ;;\n'
            '    "$AGENT_SESSION_NVME_HOME") blocks=${TEST_NVME_BLOCKS:-} ;;\n'
            '    *) exit 2 ;;\n'
            'esac\n'
            '[[ -n "$blocks" ]] || exit 1\n'
            'printf "%s 4096\\n" "$blocks"',
        )
        self.agent = self.root / "omp"
        executable(
            self.agent,
            'printf "%s\\n" "GOTMPDIR=${GOTMPDIR-}" "GOCACHE=${GOCACHE-}" '
            '"AGENT_SESSION_SCRATCH=${AGENT_SESSION_SCRATCH-}" "TMPDIR=${TMPDIR-}" '
            '"GOMODCACHE=${GOMODCACHE-}" "UV_CACHE_DIR=${UV_CACHE_DIR-}" "CARGO_HOME=${CARGO_HOME-}"',
        )
        self.base = {
            "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(self.root),
            "USER": USER,
            "DOTFILES_DIR": str(dotfiles),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "AGENT_SESSION_NVME_HOME": str(self.nvme),
            "AGENT_SESSION_SCRATCH_HOME": str(self.scratch),
        }

    def run_agent(self, env: dict[str, str] | None = None) -> dict[str, str]:
        result = subprocess.run(
            [str(SCRIPT), str(self.agent)],
            env={**self.base, **(env or {})},
            cwd=self.root,
            capture_output=True,
            text=True,
            check=True,
        )
        return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)

    def test_gomodcache_prefers_scratch_but_keeps_a_caller_override(self) -> None:
        self.assertEqual(self.run_agent()["GOMODCACHE"], str(self.nvme / "gomodcache"))

        self.scratch.mkdir()
        custom = str(self.root / "custom-go-mod")
        self.assertEqual(self.run_agent({"GOMODCACHE": custom})["GOMODCACHE"], custom)
        self.assertEqual(self.run_agent()["GOMODCACHE"], str(self.scratch / "gomodcache"))
        self.assertTrue((self.scratch / "gomodcache").is_dir())

    def test_gomodcache_replaces_the_inherited_nvme_default(self) -> None:
        self.scratch.mkdir()
        out = self.run_agent({"GOMODCACHE": str(self.nvme / "gomodcache")})
        self.assertEqual(out["GOMODCACHE"], str(self.scratch / "gomodcache"))

    def test_gomodcache_falls_back_when_scratch_cache_is_a_file(self) -> None:
        self.scratch.mkdir()
        (self.scratch / "gomodcache").touch()
        self.assertEqual(self.run_agent()["GOMODCACHE"], str(self.nvme / "gomodcache"))

    @unittest.skipIf(os.geteuid() == 0, "root can write to a directory without write permission")
    def test_gomodcache_falls_back_when_scratch_cache_is_not_writable(self) -> None:
        candidate = self.scratch / "gomodcache"
        candidate.mkdir(parents=True)
        candidate.chmod(0o500)
        self.addCleanup(candidate.chmod, 0o700)
        self.assertFalse(os.access(candidate, os.W_OK))
        default = str(self.nvme / "gomodcache")
        self.assertEqual(self.run_agent({"GOMODCACHE": default})["GOMODCACHE"], default)

    @unittest.skipIf(os.geteuid() == 0, "root can search a directory without search permission")
    def test_gomodcache_falls_back_when_scratch_cache_cannot_be_searched(self) -> None:
        candidate = self.scratch / "gomodcache"
        candidate.mkdir(parents=True)
        candidate.chmod(0o200)
        self.addCleanup(candidate.chmod, 0o700)
        self.assertTrue(os.access(candidate, os.W_OK))
        self.assertFalse(os.access(candidate, os.X_OK))
        default = str(self.nvme / "gomodcache")
        self.assertEqual(self.run_agent({"GOMODCACHE": default})["GOMODCACHE"], default)

    def test_nested_launch_keeps_its_parents_gomodcache(self) -> None:
        parent = self.run_agent()
        self.assertEqual(parent["GOMODCACHE"], str(self.nvme / "gomodcache"))
        self.scratch.mkdir()
        child = self.run_agent(
            {"AGENT_SESSION_SCRATCH": parent["AGENT_SESSION_SCRATCH"], "GOMODCACHE": parent["GOMODCACHE"]}
        )
        self.assertEqual(child["GOMODCACHE"], parent["GOMODCACHE"])
        self.assertEqual(child["AGENT_SESSION_SCRATCH"], parent["AGENT_SESSION_SCRATCH"])

    def test_two_sessions_get_different_gotmpdirs_under_their_own_scratch(self) -> None:
        shared = str(self.nvme / "gotmp")
        first = self.run_agent({"GOTMPDIR": shared})
        second = self.run_agent({"GOTMPDIR": shared})
        self.assertNotEqual(first["GOTMPDIR"], second["GOTMPDIR"])
        for out in (first, second):
            self.assertEqual(out["GOTMPDIR"], out["AGENT_SESSION_SCRATCH"] + "/gotmp")
            self.assertTrue(out["AGENT_SESSION_SCRATCH"].startswith(str(self.nvme / "session-tmp") + "/"))
            self.assertTrue(Path(out["GOTMPDIR"]).is_dir())

    def test_an_unset_gotmpdir_also_gets_the_sessions_own(self) -> None:
        out = self.run_agent()
        self.assertEqual(out["GOTMPDIR"], out["AGENT_SESSION_SCRATCH"] + "/gotmp")

    def test_a_value_the_caller_set_wins(self) -> None:
        own = self.root / "my-gotmp"
        own.mkdir()
        out = self.run_agent({"GOTMPDIR": str(own)})
        self.assertEqual(out["GOTMPDIR"], str(own))

    def test_a_nested_launch_keeps_its_parent_sessions_gotmpdir(self) -> None:
        parent = self.run_agent()
        child = self.run_agent(
            {"AGENT_SESSION_SCRATCH": parent["AGENT_SESSION_SCRATCH"], "GOTMPDIR": parent["GOTMPDIR"]}
        )
        self.assertEqual(child["GOTMPDIR"], parent["GOTMPDIR"])
        self.assertEqual(child["AGENT_SESSION_SCRATCH"], parent["AGENT_SESSION_SCRATCH"])

    def test_session_disk_choice_keeps_build_cache_shared(self) -> None:
        gib_in_blocks = 2**30 // 4096
        self.scratch.mkdir()
        for case, scratch_blocks, nvme_blocks, expected in (
            ("scratch-more", 1500 * gib_in_blocks, 1200 * gib_in_blocks, self.scratch),
            ("nvme-more", 550 * gib_in_blocks, 1000 * gib_in_blocks + 1, self.nvme),
            ("both-over-nvme-more", 1200 * gib_in_blocks, 1500 * gib_in_blocks, self.nvme),
            ("both-under", 550 * gib_in_blocks, 900 * gib_in_blocks, self.scratch),
            ("at-threshold", 550 * gib_in_blocks, 1000 * gib_in_blocks, self.scratch),
            ("tie", 1200 * gib_in_blocks, 1200 * gib_in_blocks, self.scratch),
            ("scratch-stat-failed", "", 1500 * gib_in_blocks, self.scratch),
            ("nvme-stat-failed", 550 * gib_in_blocks, "", self.scratch),
        ):
            with self.subTest(case=case):
                out = self.run_agent({
                    "TEST_SCRATCH_BLOCKS": str(scratch_blocks),
                    "TEST_NVME_BLOCKS": str(nvme_blocks),
                })
                temp = Path(out["TMPDIR"])
                self.assertEqual(temp.parent, expected / "session-tmp")
                self.assertEqual(out["AGENT_SESSION_SCRATCH"], str(temp))
                self.assertEqual(out["GOTMPDIR"], str(temp / "gotmp"))
                self.assertTrue((temp / "gotmp").is_dir())
                self.assertEqual(out["GOCACHE"], str(self.scratch / "gocache"))
                self.assertEqual(out["GOMODCACHE"], str(self.scratch / "gomodcache"))
                self.assertEqual(out["UV_CACHE_DIR"], str(self.scratch / "cache" / "uv"))
                self.assertEqual(out["CARGO_HOME"], str(self.nvme / "cargo"))

    def test_without_scratch_session_temp_and_build_cache_stay_on_nvme(self) -> None:
        out = self.run_agent()
        temp = Path(out["TMPDIR"])
        self.assertEqual(temp.parent, self.nvme / "session-tmp")
        self.assertEqual(out["AGENT_SESSION_SCRATCH"], str(temp))
        self.assertEqual(out["GOTMPDIR"], str(temp / "gotmp"))
        self.assertEqual(out["GOCACHE"], str(self.nvme / "gocache"))

    def test_nested_launch_keeps_its_parent_temp_after_disk_choice_changes(self) -> None:
        self.scratch.mkdir()
        parent = self.run_agent({
            "TEST_SCRATCH_BLOCKS": str(1500 * 2**18),
            "TEST_NVME_BLOCKS": str(500 * 2**18),
        })
        child = self.run_agent({
            **parent,
            "TEST_SCRATCH_BLOCKS": str(500 * 2**18),
            "TEST_NVME_BLOCKS": str(1500 * 2**18),
        })
        self.assertEqual(child["TMPDIR"], parent["TMPDIR"])
        self.assertEqual(child["AGENT_SESSION_SCRATCH"], parent["AGENT_SESSION_SCRATCH"])
        self.assertEqual(child["GOTMPDIR"], parent["GOTMPDIR"])
        self.assertEqual(child["GOCACHE"], str(self.scratch / "gocache"))

    def test_gocache_stays_shared(self) -> None:
        first, second = self.run_agent(), self.run_agent()
        self.assertEqual(first["GOCACHE"], second["GOCACHE"])
        self.assertEqual(first["GOCACHE"], str(self.nvme / "gocache"))


if __name__ == "__main__":
    unittest.main()
