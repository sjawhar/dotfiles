#!/usr/bin/env python3
"""shims/pulumi runs the real pulumi when PATH is empty, or names only directories without the utilities it calls.

On 2027-01-01, 9 Root tests in theorem-labs/agent-infra ran pulumi with an empty PATH and failed through shims/pulumi,
which called readlink, dirname, awk and jq by name: it exited 127 at its first line ("readlink: command not found").
The real pulumi binary passes those tests. With readlink and dirname found, the walk up from the working directory to
a Pulumi.yaml then looped without end: there dirname failed inside a condition, where set -e does not stop the shim,
and left the directory empty. The shim now runs readlink, dirname and awk with `command -p`, from the system's default
path, and jq from PATH first, then from the default path.

Technique: a stub mise under DOTFILES_DIR that names a stub pulumi, which prints its arguments and the
PULUMI_BACKEND_URL the shim gave it. Each case runs the shim by its path with PATH empty, or naming only an empty
directory, in a cgroup under a timeout (BoundedTestCase.launch), so a loop fails the case instead of hanging.
"""
from __future__ import annotations

import json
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
        stub = write_executable(self.root / "real" / "pulumi",
                                '#!/bin/sh\nprintf "pulumi %s backend=%s\\n" "$*" "${PULUMI_BACKEND_URL-unset}"\n')
        _ = write_executable(self.dotfiles / "bin" / "mise", (
            '#!/bin/sh\n'
            f'if [ "$1" = which ] && [ "$2" = pulumi ]; then printf "%s\\n" {shlex.quote(str(stub))}; exit 0; fi\n'
            'exit 1\n'))
        for directory in (self.work, *self.work.parents):
            for name in ("Pulumi.yaml", "Pulumi.yml"):
                self.assertFalse((directory / name).exists(), f"{directory / name} would name this test's backend")

    def run_shim(self, path: str, *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        env = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "PATH": path,
            "DOTFILES_DIR": str(self.dotfiles),
            "MISE_DATA_DIR": str(self.root / "mise"),
        }
        return self.launch([str(SHIM), "version"], cwd=cwd or self.work, env=env, timeout=TIMEOUT)

    def assert_runs_pulumi(self, result: subprocess.CompletedProcess[str], backend: str) -> None:
        self.assertEqual((result.returncode, result.stdout), (0, f"pulumi version backend={backend}\n"),
                         f"stderr: {result.stderr[-2000:]}")

    def paths(self) -> tuple[str, str]:
        """An empty PATH, the current directory to the shell, and a PATH of one directory that holds nothing."""
        return "", str(self.empty)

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
        if shutil.which("jq", path="/bin:/usr/bin") is None:
            self.skipTest("no jq in /bin or /usr/bin, the default path `command -p` searches")
        credentials = self.home / ".pulumi" / "credentials.json"
        credentials.parent.mkdir()
        _ = credentials.write_text(json.dumps({"current": "https://api.pulumi.com"}), encoding="utf-8")
        for path in self.paths():
            with self.subTest(path=path):
                self.assert_runs_pulumi(self.run_shim(path), "unset")

    def test_a_jq_on_path_is_read_before_the_default_path(self) -> None:
        credentials = self.home / ".pulumi" / "credentials.json"
        credentials.parent.mkdir()
        _ = credentials.write_text("{}", encoding="utf-8")
        jq_only = write_executable(self.root / "jq-only" / "jq", "#!/bin/sh\necho https://api.pulumi.com\n").parent
        self.assert_runs_pulumi(self.run_shim(str(jq_only)), "unset")
