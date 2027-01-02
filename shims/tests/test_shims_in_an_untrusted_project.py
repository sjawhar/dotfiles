#!/usr/bin/env python3
"""shims/az, shims/secrets and shims/pulumi run the install that mise's global configuration pins when the tool after
them on PATH is mise's own shim, whatever mise.toml the caller's directory holds. None of them, and neither shims/claude
nor shims/codex, makes mise trust that mise.toml.

On 2026-12-24 an agent's az on a Google VM stopped at its sign-in with `mise ERROR ... mise.toml are not trusted`: the az
the shim took from PATH was mise's own shim, which reads the mise.toml of the directory it runs in and refuses one mise
does not trust. shims/secrets and shims/pulumi took their tool from PATH the same way.

Technique: this machine's mise, reached through links to it named for each tool, as mise's shims are: PATH holds mise
only where SYSTEM_PATH does, and DOTFILES_DIR names a dir with no bin/mise. A HOME whose ~/.config/mise/config.toml,
mise's default global configuration, pins each tool with paranoid on, and MISE_SYSTEM_CONFIG_DIR naming an empty dir.
Each pinned install is a stub that prints its tool, its version, its arguments and the PROJECT_ENV it got. The project's
mise.toml sets PROJECT_ENV, and mise refuses that mise.toml before and after each call, so a fixture mise trusts, or a
shim that trusts the file, fails the case. Each case runs each shim in the test's root, where no mise.toml applies, and
in the project.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import override

from bounded_launch import BoundedTestCase, write_executable

SHIMS = Path(__file__).resolve().parents[1]
SYSTEM_PATH = "/usr/bin:/bin"
SETTINGS = "[settings]\nparanoid = true\n"
PINS = """
[tool_alias]
secrets = "github:sjawhar/forward"

[tools]
"pipx:azure-cli" = "2.0.0"
pulumi = "3.0.0"
secrets = "1.0.0"
"""
# Each shim's tool: the dir mise installs it in under the data dir's installs, the version PINS pins, and the
# executable's path inside the install.
TOOLS = {
    "az": ("pipx-azure-cli", "2.0.0", "bin/az"),
    "pulumi": ("pulumi", "3.0.0", "pulumi/pulumi"),
    "secrets": ("secrets", "1.0.0", "bin/secrets"),
}


class PinnedToolShimsInAProjectMiseDoesNotTrust(BoundedTestCase):
    mise: str = ""
    home: Path = Path()
    config: Path = Path()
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
        self.config = self.home / ".config" / "mise" / "config.toml"
        self.config.parent.mkdir(parents=True)
        _ = self.config.write_text(SETTINGS + PINS, encoding="utf-8")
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

    def install(self, data: Path, tool: str, version: str) -> None:
        """A stub install of TOOL at VERSION in the mise data dir DATA."""
        directory, _, executable = TOOLS[tool]
        _ = write_executable(data / "installs" / directory / version / executable,
                             f'#!/bin/sh\necho "{tool} {version} args=$* project_env=${{PROJECT_ENV-unset}}"\n')

    def installs(self, data: Path) -> None:
        """A stub install of each tool at its pin in the mise data dir DATA."""
        for tool, (_, version, _) in TOOLS.items():
            self.install(data, tool, version)

    def links(self, directory: Path) -> Path:
        """Links to mise in DIRECTORY, one named for each tool, as mise makes its shims."""
        directory.mkdir(parents=True)
        for tool in TOOLS:
            (directory / tool).symlink_to(self.mise)
        return directory

    def assert_mise_refuses(self, project: Path, links: Path, env: dict[str, str], tool: str = "az") -> None:
        """mise's own shim for TOOL refuses PROJECT's mise.toml, with CI and MISE_YES unset."""
        env = {name: value for name, value in env.items() if name not in ("CI", "MISE_YES")}
        refused = self.launch([str(links / tool), "version"], cwd=project, env=env)
        self.assertEqual((refused.returncode, refused.stdout), (1, ""), refused.stderr)
        self.assertIn("not trusted", refused.stderr)

    def assert_each_shim_runs(self, links: Path, env: dict[str, str], *, project: Path | None = None,
                              versions: dict[str, str] | None = None) -> None:
        """Each shim, in the test's root and in PROJECT (self.project, which mise refuses, unless given), runs its
        tool at the version VERSIONS names (the pin in PINS for a tool it does not name)."""
        env = {**env, "PATH": f"{SHIMS}{os.pathsep}{links}{os.pathsep}{SYSTEM_PATH}"}
        untrusted = project is None
        project = project or self.project
        for tool, (_, pin, _) in TOOLS.items():
            version = (versions or {}).get(tool, pin)
            for where, cwd in (("outside", self.root), ("project", project)):
                with self.subTest(shim=tool, where=where):
                    if untrusted:
                        self.assert_mise_refuses(project, links, env)
                    result = self.launch([str(SHIMS / tool), "version"], cwd=cwd, env=env)
                    self.assertEqual((result.returncode, result.stdout),
                                     (0, f"{tool} {version} args=version project_env=unset\n"), result.stderr)
                    if untrusted:
                        self.assert_mise_refuses(project, links, env)

    def test_each_shim_runs_the_pinned_install_there(self) -> None:
        data = self.root / "mise-data"
        self.installs(data)
        self.assert_each_shim_runs(self.links(data / "shims"), {**self.env, "MISE_DATA_DIR": str(data)})

    def test_with_no_pinned_install_each_shim_stops_the_same_way_there(self) -> None:
        data = self.root / "mise-data"
        links = self.links(data / "shims")
        env = {**self.env, "MISE_DATA_DIR": str(data), "PATH": f"{SHIMS}{os.pathsep}{links}{os.pathsep}{SYSTEM_PATH}"}
        for tool in TOOLS:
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
        self.assert_each_shim_runs(self.links(self.root / "mise-shims"), {**self.env, "MISE_DATA_DIR": str(data)})

    def test_with_mise_data_dir_unset_the_data_dir_is_the_one_holding_the_shim(self) -> None:
        """An empty ~/.mise, the first data dir the shims look for, beside mise's own default, ~/.local/share/mise,
        which holds the installs and the shim on PATH."""
        (self.home / ".mise").mkdir()
        data = self.home / ".local" / "share" / "mise"
        self.installs(data)
        self.assert_each_shim_runs(self.links(data / "shims"), self.env)

    def test_an_explicit_mise_data_dir_is_kept_whatever_data_dir_holds_the_shim(self) -> None:
        """A pod's layout too: MISE_DATA_DIR names the dir with the installs, and the shims on PATH are in
        ~/.local/share/mise/shims, another dir the shims would take for a data dir, which holds no install."""
        data = self.root / "mise-data"
        self.installs(data)
        links = self.links(self.home / ".local" / "share" / "mise" / "shims")
        self.assert_each_shim_runs(links, {**self.env, "MISE_DATA_DIR": str(data)})

    def test_pins_beside_the_global_config_count(self) -> None:
        """mise reads the conf.d/*.toml and config.local.toml beside ~/.config/mise/config.toml only when
        MISE_GLOBAL_CONFIG_FILE is unset."""
        data = self.root / "mise-data"
        self.installs(data)
        links = self.links(data / "shims")
        for beside in ("conf.d/pins.toml", "config.local.toml"):
            with self.subTest(pins=beside):
                _ = self.config.write_text(SETTINGS, encoding="utf-8")
                pins = self.config.parent / beside
                pins.parent.mkdir(exist_ok=True)
                _ = pins.write_text(PINS, encoding="utf-8")
                self.assert_each_shim_runs(links, {**self.env, "MISE_DATA_DIR": str(data)})
                pins.unlink()

    def test_with_no_global_config_under_home_the_checkouts_mise_toml_is_the_one_asked(self) -> None:
        """A moved HOME, with no ~/.config/mise/config.toml: the shims name the checkout's mise.toml (DOTFILES_DIR's)
        to mise as its global configuration."""
        dotfiles = self.root / "dotfiles"
        dotfiles.mkdir()
        _ = (dotfiles / "mise.toml").write_text(SETTINGS + PINS, encoding="utf-8")
        self.config.unlink()
        data = self.root / "mise-data"
        self.installs(data)
        self.assert_each_shim_runs(self.links(data / "shims"),
                                   {**self.env, "MISE_DATA_DIR": str(data), "DOTFILES_DIR": str(dotfiles)})

    def test_in_an_agent_shell_the_project_stays_untrusted(self) -> None:
        """Agent shells set CI=true. Under CI or MISE_YES, mise 2026.8.12 trusts the mise.toml it is asked to read,
        paranoid or not, and records that trust, so a lookup that reads the caller's directory must run with CI and
        MISE_YES off. mise 2026.10.11 does not, so only an older mise can fail this case."""
        data = self.root / "mise-data"
        self.installs(data)
        links = self.links(data / "shims")
        for caller in ({"CI": "true"}, {"MISE_YES": "1"}):
            with self.subTest(caller=caller):
                self.assert_each_shim_runs(links, {**self.env, "MISE_DATA_DIR": str(data), **caller})

    def test_in_a_trusted_project_pulumi_runs_its_pin_and_az_and_secrets_the_global_one(self) -> None:
        """A project mise trusts by path (trusted_config_paths) that pins each tool one version up: shims/pulumi asks
        for the project's pin first, with CI and MISE_YES off. shims/az and shims/secrets ask mise only with -C /."""
        trusted = self.root / "trusted"
        project = trusted / "project"
        project.mkdir(parents=True)
        project_pins = {"az": "2.1.0", "pulumi": "3.1.0", "secrets": "1.1.0"}
        _ = (project / "mise.toml").write_text(
            '[tool_alias]\nsecrets = "github:sjawhar/forward"\n\n'
            f'[tools]\n"pipx:azure-cli" = "{project_pins["az"]}"\npulumi = "{project_pins["pulumi"]}"\n'
            f'secrets = "{project_pins["secrets"]}"\n\n[env]\nPROJECT_ENV = "{project}"\n', encoding="utf-8")
        _ = self.config.write_text(f'{SETTINGS}trusted_config_paths = ["{trusted}"]\n{PINS}', encoding="utf-8")
        data = self.root / "mise-data"
        self.installs(data)
        for tool, version in project_pins.items():
            self.install(data, tool, version)
        links = self.links(data / "shims")
        expected = {"az": TOOLS["az"][1], "pulumi": project_pins["pulumi"], "secrets": TOOLS["secrets"][1]}
        for caller in ({}, {"CI": "true"}, {"MISE_YES": "1"}):
            env = {**self.env, "MISE_DATA_DIR": str(data), **caller,
                   "PATH": f"{SHIMS}{os.pathsep}{links}{os.pathsep}{SYSTEM_PATH}"}
            for tool, version in expected.items():
                with self.subTest(caller=caller, shim=tool):
                    result = self.launch([str(SHIMS / tool), "version"], cwd=project, env=env)
                    self.assertEqual((result.returncode, result.stdout),
                                     (0, f"{tool} {version} args=version project_env=unset\n"), result.stderr)

    def test_in_an_agent_shell_claude_and_codex_leave_the_project_untrusted(self) -> None:
        """shims/claude, and shims/codex, a link to it, ask mise for a project's pin first when no real claude or codex
        is on PATH, so that lookup runs with CI and MISE_YES off as well. Only a mise that trusts under CI or MISE_YES,
        such as 2026.8.12, can fail this case."""
        agents = ("claude", "codex")
        _ = self.config.write_text(
            f'{SETTINGS}\n[tool_alias]\nclaude = "github:anthropics/claude-code"\ncodex = "github:openai/codex"\n\n'
            '[tools]\nclaude = "1.0.0"\ncodex = "1.0.0"\n', encoding="utf-8")
        data = self.root / "mise-data"
        links = data / "shims"
        links.mkdir(parents=True)
        for tool in agents:
            _ = write_executable(data / "installs" / tool / "1.0.0" / "bin" / tool,
                                 f'#!/bin/sh\necho "{tool} 1.0.0 args=$* project_env=${{PROJECT_ENV-unset}}"\n')
            (links / tool).symlink_to(self.mise)
        for caller in ({"CI": "true"}, {"MISE_YES": "1"}):
            env = {**self.env, "MISE_DATA_DIR": str(data), **caller,
                   "PATH": f"{SHIMS}{os.pathsep}{links}{os.pathsep}{SYSTEM_PATH}"}
            for tool in agents:
                for where, cwd in (("outside", self.root), ("project", self.project)):
                    with self.subTest(caller=caller, shim=tool, where=where):
                        self.assert_mise_refuses(self.project, links, env, tool)
                        result = self.launch([str(SHIMS / tool), "--version"], cwd=cwd, env=env)
                        self.assertEqual((result.returncode, result.stdout),
                                         (0, f"{tool} 1.0.0 args=--version project_env=unset\n"), result.stderr)
                        self.assert_mise_refuses(self.project, links, env, tool)

    def test_in_an_agent_shell_an_npm_install_of_codex_runs_the_pinned_node(self) -> None:
        """An npm install's launcher runs the node on PATH, as codex's does, and on a pod that node is mise's own shim:
        under CI or MISE_YES, mise 2026.8.12 trusts and records the caller's mise.toml there, and 2026.10.11 refuses
        it. shims/claude puts the node mise pins ahead of it. Each caller gets a project of its own, so a trust record
        one writes fails only its own subtests."""
        _ = self.config.write_text(
            f'{SETTINGS}\n[tool_alias]\ncodex = "github:openai/codex"\n\n[tools]\ncodex = "1.0.0"\nnode = "22.0.0"\n',
            encoding="utf-8")
        data = self.root / "mise-data"
        links = data / "shims"
        links.mkdir(parents=True)
        _ = write_executable(data / "installs" / "codex" / "1.0.0" / "bin" / "codex",
                             '#!/bin/sh\nexec node "${0%/*}/codex.js" "$@"\n')
        _ = write_executable(data / "installs" / "node" / "22.0.0" / "bin" / "node",
                             '#!/bin/sh\nscript="${1##*/}"\nshift\n'
                             'echo "node 22.0.0 script=$script args=$* project_env=${PROJECT_ENV-unset}"\n')
        for tool in ("codex", "node"):
            (links / tool).symlink_to(self.mise)
        for caller in ({"CI": "true"}, {"MISE_YES": "1"}):
            project = self.root / f"project-{next(iter(caller))}"
            project.mkdir()
            _ = (project / "mise.toml").write_text(f'[env]\nPROJECT_ENV = "{project}"\n', encoding="utf-8")
            env = {**self.env, "MISE_DATA_DIR": str(data), **caller,
                   "PATH": f"{SHIMS}{os.pathsep}{links}{os.pathsep}{SYSTEM_PATH}"}
            for where, cwd in (("outside", self.root), ("project", project)):
                with self.subTest(caller=caller, where=where):
                    self.assert_mise_refuses(project, links, env, "codex")
                    result = self.launch([str(SHIMS / "codex"), "--version"], cwd=cwd, env=env)
                    self.assertEqual((result.returncode, result.stdout),
                                     (0, "node 22.0.0 script=codex.js args=--version project_env=unset\n"),
                                     result.stderr)
                    self.assert_mise_refuses(project, links, env, "codex")
