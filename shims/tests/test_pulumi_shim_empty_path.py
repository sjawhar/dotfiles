#!/usr/bin/env python3
"""shims/pulumi runs the real pulumi when PATH is empty, or names only directories without the utilities it calls.

On 2027-01-01, the 9 tests in theorem-labs/agent-infra's root/handqueryremoval_test.go ran pulumi with PATH set to an
empty temporary directory and failed through shims/pulumi, which called readlink, dirname, awk and jq by name: it
exited 127 at line 4 ("readlink: command not found"). The real pulumi binary passes those tests. With readlink found,
line 5's dirname exited 127 the same way; with both found, the walk up from the working directory to a Pulumi.yaml
looped without end: its dirname failed inside a condition, where set -e does not stop the shim, and left the directory
empty. The shim now runs readlink, dirname and awk with `command -p`, from the system's default path, and jq from a
PATH that is not empty, then with `command -p`.

Technique: a stub mise under DOTFILES_DIR that names a stub pulumi, which prints its arguments and the
PULUMI_BACKEND_URL the shim gave it. Each case runs the shim by its path in a cgroup under a timeout
(BoundedTestCase.launch), so a loop fails the case instead of hanging.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import override

from bounded_launch import BoundedTestCase, write_executable

SHIM = Path(__file__).resolve().parents[1] / "pulumi"
TIMEOUT = 30


class PulumiShimEmptyPath(BoundedTestCase):
    dotfiles: Path = Path()
    work: Path = Path()
    empty: Path = Path()

    @override
    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        self.dotfiles, self.work, self.empty = (self.root / name for name in ("dotfiles", "work", "empty"))
        self.work.mkdir()
        self.empty.mkdir()
        self.write_mise(write_executable(
            self.root / "real" / "pulumi",
            '#!/bin/sh\nprintf "pulumi %s backend=%s\\n" "$*" "${PULUMI_BACKEND_URL-unset}"\n'))
        for directory in (self.work, *self.work.parents):
            for name in ("Pulumi.yaml", "Pulumi.yml"):
                self.assertFalse((directory / name).exists(), f"{directory / name} would name this test's backend")

    def write_mise(self, pulumi: Path) -> None:
        """The stub mise the shim falls back to: `mise which pulumi` prints PULUMI."""
        _ = write_executable(self.dotfiles / "bin" / "mise", (
            '#!/bin/sh\n'
            f'if [ "$1" = which ] && [ "$2" = pulumi ]; then printf "%s\\n" {shlex.quote(str(pulumi))}; exit 0; fi\n'
            'exit 1\n'))

    def run_shim(self, path: str, *, cwd: Path | None = None, home: bool = True) -> subprocess.CompletedProcess[str]:
        env = {
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "PATH": path,
            "DOTFILES_DIR": str(self.dotfiles),
            "MISE_DATA_DIR": str(self.root / "mise"),
        }
        if home:
            env["HOME"] = str(self.home)
        return self.launch([str(SHIM), "version"], cwd=cwd or self.work, env=env, timeout=TIMEOUT)

    def assert_runs_pulumi(self, result: subprocess.CompletedProcess[str], backend: str) -> None:
        self.assertEqual((result.returncode, result.stdout), (0, f"pulumi version backend={backend}\n"),
                         f"stderr: {result.stderr[-2000:]}")

    def paths(self) -> tuple[str, str]:
        """An empty PATH, the current directory to the shell, and a PATH of one directory that holds nothing."""
        return "", str(self.empty)

    def write_credentials(self, content: str) -> None:
        credentials = self.home / ".pulumi" / "credentials.json"
        credentials.parent.mkdir()
        _ = credentials.write_text(content, encoding="utf-8")

    def test_outside_a_project_it_runs_the_real_pulumi_on_the_local_backend(self) -> None:
        for path in self.paths():
            with self.subTest(path=path):
                self.assert_runs_pulumi(self.run_shim(path), "file://~")

    def test_a_project_that_names_its_backend_keeps_it(self) -> None:
        project = self.work / "project"
        project.mkdir()
        _ = (project / "Pulumi.yaml").write_text("name: p\nbackend:\n  url: gs://bucket\n", encoding="utf-8")
        for path in self.paths():
            with self.subTest(path=path):
                self.assert_runs_pulumi(self.run_shim(path, cwd=project), "unset")

    def test_a_login_keeps_its_backend(self) -> None:
        if shutil.which("jq", path=os.confstr("CS_PATH") or "") is None:
            self.skipTest("no jq in the default path that `command -p` searches")
        self.write_credentials(json.dumps({"current": "https://api.pulumi.com"}))
        for path in self.paths():
            with self.subTest(path=path):
                self.assert_runs_pulumi(self.run_shim(path), "unset")

    def test_a_jq_on_path_is_read_before_the_default_path(self) -> None:
        self.write_credentials("{}")
        jq_only = write_executable(self.root / "jq-only" / "jq", "#!/bin/sh\necho https://api.pulumi.com\n").parent
        self.assert_runs_pulumi(self.run_shim(str(jq_only)), "unset")

    def test_with_path_empty_a_jq_in_the_working_directory_is_not_run(self) -> None:
        self.write_credentials("{}")
        _ = write_executable(self.work / "jq", "#!/bin/sh\necho https://api.pulumi.com\n")
        self.assert_runs_pulumi(self.run_shim(""), "file://~")

    def test_with_home_unset_it_runs_the_real_pulumi(self) -> None:
        for path in self.paths():
            with self.subTest(path=path):
                self.assert_runs_pulumi(self.run_shim(path, home=False), "file://~")

    def test_a_mise_that_names_the_shim_itself_is_not_run(self) -> None:
        self.write_mise(SHIM)
        for path in self.paths():
            with self.subTest(path=path):
                result = self.run_shim(path)
                self.assertEqual(result.returncode, 127, result.stderr[-2000:])
                self.assertIn("shims/pulumi: no real pulumi on PATH", result.stderr)
                self.assertIn("names none", result.stderr)
