#!/usr/bin/env python3
"""devbox/idle-worktree-sweep: run the pinned agent-infra sweep once over each known root.

Technique: a scratch agent-infra repository holds a stand-in sweep whose idle_worktree_pass records
its arguments under $HOME; the runner is copied with its PIN and DIGEST lines set to that commit and file.
`findmnt` is a stub that prints a mount table from $FAKE_MOUNT_T and $FAKE_MOUNTS, and the
capability prefix (IDLE_SWEEP_SUDO) is empty, so no sudo runs.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

RUNNER = Path(__file__).resolve().parents[2] / "devbox" / "idle-worktree-sweep"
STAND_IN = 'idle_worktree_pass() { printf "%s|" "$@" >> "$HOME/passes"; printf "\\n" >> "$HOME/passes"; }\n'
FINDMNT = """#!/bin/sh
if [ "$4" = -T ] || [ "$5" = -T ]; then
    printf '%s\\n' "$FAKE_MOUNT_T"
else
    printf '%s\\n' "$FAKE_MOUNTS"
fi
"""


def git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(["/usr/bin/git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


class IdleWorktreeSweepRunner(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.tmp)], check=False)
        self.home = self.tmp / "home" / "sami"
        self.home.mkdir(parents=True)
        self.repo = self.tmp / "agent-infra"
        (self.repo / "sessions/workload").mkdir(parents=True)
        (self.repo / "sessions/workload/idle-worktree-sweep.sh").write_text(STAND_IN, encoding="utf-8")
        git(self.repo, "init", "-q")
        git(self.repo, "add", "-A")
        git(self.repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "sweep")
        self.pin = git(self.repo, "rev-parse", "HEAD")
        self.digest = hashlib.sha256(STAND_IN.encode()).hexdigest()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "findmnt").write_text(FINDMNT, encoding="utf-8")
        (self.bin / "findmnt").chmod(0o755)
        self.src = self.home / "src"
        self.src.mkdir()
        self.bazel = self.home / ".cache/bazel/_bazel_sami"
        self.bazel.mkdir(parents=True)

    def run_runner(self, *args: str, digest: str | None = None) -> subprocess.CompletedProcess[str]:
        runner = self.tmp / "idle-worktree-sweep"
        text = RUNNER.read_text(encoding="utf-8")
        text, pins = re.subn(r"^PIN=[0-9a-f]{40}$", f"PIN={self.pin}", text, flags=re.M)
        text, digests = re.subn(r"^DIGEST=[0-9a-f]{64}$", f"DIGEST={digest or self.digest}", text, flags=re.M)
        self.assertEqual((pins, digests), (1, 1), "the runner pins no full commit and SHA-256")
        runner.write_text(text, encoding="utf-8")
        runner.chmod(0o755)
        home_target = str(self.tmp / "home")
        env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "IDLE_SWEEP_REPO": str(self.repo),
            "IDLE_SWEEP_ROOTS": "\n".join([str(self.src), str(self.home / "pod-work"), str(self.bazel)]),
            "IDLE_SWEEP_STATE": str(self.tmp / "state"),
            "IDLE_SWEEP_SUDO": "",
            "FAKE_MOUNT_T": f"7:1 /home {home_target}",
            "FAKE_MOUNTS": "\n".join([f"7:1 /home {home_target}", f"7:1 / {self.tmp}/nvme",
                                      "7:1 /docker /var/lib/docker", "8:2 / /other"]),
        }
        return subprocess.run([str(runner), *args], capture_output=True, text=True, env=env, timeout=60)

    def passes(self) -> list[list[str]]:
        path = self.home / "passes"
        if not path.exists():
            return []
        return [line.rstrip("|").split("|") for line in path.read_text(encoding="utf-8").splitlines()]

    def test_a_dry_run_passes_over_each_root_that_exists_with_its_other_names_and_the_accepted_lock(self) -> None:
        result = self.run_runner("--dry-run")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        alias = lambda root: f".={self.tmp}/nvme/home/sami/{root.relative_to(self.home)}"
        self.assertEqual(self.passes(), [
            ["dry-run", "48", str(self.src), "--binds", alias(self.src),
             "--accept-lock", "agent session: locked on add (AGENTC-431)"],
            ["dry-run", "48", str(self.bazel), "--binds", alias(self.bazel),
             "--accept-lock", "agent session: locked on add (AGENTC-431)"],
        ])
        self.assertEqual(list((self.tmp / "state").glob("sweep.*")), [], "the runner left its copy of the sweep")

    def test_a_timer_run_deletes(self) -> None:
        result = self.run_runner()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([p[0] for p in self.passes()], ["delete", "delete"])

    def test_a_sweep_that_is_not_the_pinned_file_runs_nothing(self) -> None:
        result = self.run_runner("--dry-run", digest="0" * 64)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("nothing ran", result.stderr)
        self.assertEqual(self.passes(), [])

    def test_an_unknown_argument_is_refused(self) -> None:
        result = self.run_runner("--now")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(self.passes(), [])


if __name__ == "__main__":
    unittest.main()
