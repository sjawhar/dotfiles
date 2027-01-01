#!/usr/bin/env python3
"""shims/az, shims/secrets and shims/pulumi run the install that mise's global configuration pins when the tool after
them on PATH is mise's own shim, whatever mise.toml the caller's directory holds.

On 2026-12-24 an agent's az on a Google VM stopped at its sign-in with `mise ERROR ... mise.toml are not trusted`: the az
the shim took from PATH was mise's own shim, which reads the mise.toml of the directory it runs in and refuses one mise
does not trust. shims/secrets and shims/pulumi took their tool from PATH the same way.

Technique: this machine's mise, reached through links to it named for each tool, as mise's shims are: PATH holds mise
only where SYSTEM_PATH does, and DOTFILES_DIR names a dir with no bin/mise. A HOME whose ~/.config/mise/config.toml,
mise's default global configuration, pins each tool with paranoid on, and MISE_SYSTEM_CONFIG_DIR naming an empty dir.
Each pinned install is a stub that prints its name, its arguments and the PROJECT_ENV it got. The project's mise.toml
sets PROJECT_ENV, and mise refuses that mise.toml before and after each call, so a fixture mise trusts, or a shim that
trusts the file, fails the case. Each case runs each shim in the test's root, where no mise.toml applies, and in the
project.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import override

from bounded_launch import BoundedTestCase, write_executable

SHIMS = Path(__file__).resolve().parents[1]
SYSTEM_PATH = "/usr/bin:/bin"
GLOBAL_CONFIG = """[settings]
paranoid = true

[tool_alias]
secrets = "github:sjawhar/forward"

[tools]
"pipx:azure-cli" = "2.0.0"
pulumi = "3.0.0"
secrets = "1.0.0"
"""
# Each shim's tool, and where mise puts the pinned install of it under the data dir's installs.
INSTALLS = {
    "az": "pipx-azure-cli/2.0.0/bin/az",
    "pulumi": "pulumi/3.0.0/pulumi/pulumi",
    "secrets": "secrets/1.0.0/bin/secrets",
}


class PinnedToolShimsInAProjectMiseDoesNotTrust(BoundedTestCase):
    mise: str = ""
    home: Path = Path()
    project: Path = Path()
    env: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        super().setUp()
        mise = shutil.which("mise") or str(SHIMS.parent / "bin" / "mise")
        if not os.access(mise, os.X_OK):
            self.skipTest(f"no mise on PATH or at {mise}")
        self.mise = str(Path(mise).resolve())
        self.home = self.root / "home"
        config = self.home / ".config" / "mise" / "config.toml"
        config.parent.mkdir(parents=True)
        _ = config.write_text(GLOBAL_CONFIG, encoding="utf-8")
        system = self.root / "mise-system"
        system.mkdir()
        no_dotfiles = self.root / "no-dotfiles"
        no_dotfiles.mkdir()
        self.project = self.root / "project"
        self.project.mkdir()
        _ = (self.project / "mise.toml").write_text(f'[env]\nPROJECT_ENV = "{self.project}"\n', encoding="utf-8")
        # MISE_OFFLINE: a mise shim that would install a missing pin fails instead of downloading it.
        self.env = {"HOME": str(self.home), "MISE_SYSTEM_CONFIG_DIR": str(system), "DOTFILES_DIR": str(no_dotfiles),
                    "MISE_OFFLINE": "1"}

    def installs(self, data: Path) -> None:
        """A stub pinned install of each tool in the mise data dir DATA."""
        for tool, install in INSTALLS.items():
            _ = write_executable(data / "installs" / install,
                                 f'#!/bin/sh\necho "{tool} args=$* project_env=${{PROJECT_ENV-unset}}"\n')

    def links(self, directory: Path) -> Path:
        """Links to mise in DIRECTORY, one named for each tool, as mise makes its shims."""
        directory.mkdir(parents=True)
        for tool in INSTALLS:
            (directory / tool).symlink_to(self.mise)
        return directory

    def assert_mise_refuses_the_project(self, links: Path, env: dict[str, str]) -> None:
        refused = self.launch([str(links / "az"), "version"], cwd=self.project, env=env)
        self.assertEqual((refused.returncode, refused.stdout), (1, ""), refused.stderr)
        self.assertIn("not trusted", refused.stderr)

    def assert_each_shim_runs_the_pinned_install(self, links: Path, env: dict[str, str]) -> None:
        env = {**env, "PATH": f"{SHIMS}{os.pathsep}{links}{os.pathsep}{SYSTEM_PATH}"}
        for tool in INSTALLS:
            for where, cwd in (("outside", self.root), ("project", self.project)):
                with self.subTest(shim=tool, where=where):
                    self.assert_mise_refuses_the_project(links, env)
                    result = self.launch([str(SHIMS / tool), "version"], cwd=cwd, env=env)
                    self.assertEqual((result.returncode, result.stdout),
                                     (0, f"{tool} args=version project_env=unset\n"), result.stderr)
                    self.assert_mise_refuses_the_project(links, env)

    def test_each_shim_runs_the_pinned_install_there(self) -> None:
        data = self.root / "mise-data"
        self.installs(data)
        self.assert_each_shim_runs_the_pinned_install(self.links(data / "shims"), {**self.env, "MISE_DATA_DIR": str(data)})

    def test_with_no_pinned_install_each_shim_stops_the_same_way_there(self) -> None:
        data = self.root / "mise-data"
        links = self.links(data / "shims")
        env = {**self.env, "MISE_DATA_DIR": str(data), "PATH": f"{SHIMS}{os.pathsep}{links}{os.pathsep}{SYSTEM_PATH}"}
        for tool in INSTALLS:
            for where, cwd in (("outside", self.root), ("project", self.project)):
                with self.subTest(shim=tool, where=where):
                    result = self.launch([str(SHIMS / tool), "version"], cwd=cwd, env=env)
                    self.assertEqual((result.returncode, result.stdout), (127, ""), result.stderr)
                    self.assertTrue(result.stderr.startswith(f"shims/{tool}: no real {tool} on PATH"), result.stderr)

    def test_a_mise_shim_outside_the_data_dir_is_the_only_mise_there_is(self) -> None:
        """A pod's layout: MISE_DATA_DIR names one dir and mise's shims are in another (MISE_SHIMS_DIR), and the links
        there are the only way to mise."""
        if shutil.which("mise", path=SYSTEM_PATH):
            self.skipTest(f"a mise on {SYSTEM_PATH} is a way to mise too")
        data = self.root / "mise-data"
        self.installs(data)
        self.assert_each_shim_runs_the_pinned_install(self.links(self.root / "mise-shims"),
                                                      {**self.env, "MISE_DATA_DIR": str(data)})

    def test_with_mise_data_dir_unset_the_data_dir_is_the_one_holding_the_shim(self) -> None:
        """An empty ~/.mise, the first data dir the shims look for, beside mise's own default, ~/.local/share/mise,
        which holds the installs and the shim on PATH."""
        (self.home / ".mise").mkdir()
        data = self.home / ".local" / "share" / "mise"
        self.installs(data)
        self.assert_each_shim_runs_the_pinned_install(self.links(data / "shims"), self.env)
