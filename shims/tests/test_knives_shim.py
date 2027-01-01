#!/usr/bin/env python3
"""How shims/knives finds the knives it execs: a local build past it on PATH, else the pin.

Technique: a fake mise data dir holding a stale install (the version an old session's PATH
names) and the pinned one, and a `mise` stub answering `mise which -C / knives --tool
github:sjawhar/knives` with the pinned binary's path, as mise 2026.8.10 does. The stub reads
its stdin, so a shim that let mise inherit a hook's payload would hand knives an empty one.
Every hop from the shim to knives is an exec, so a resolution that leads back into a wrapper
spins in one pid until the timeout here kills it.
"""

from __future__ import annotations

import fcntl
import shutil
import stat
import subprocess
import sys
import time
import tomllib
import unittest
from pathlib import Path
from typing import cast

from bounded_launch import BoundedTestCase, write_executable

DOTFILES = Path(__file__).resolve().parents[2]
SHIM = DOTFILES / "shims" / "knives"
LOOP_TIMEOUT = 10

MISE_WHICH = r"""
cat > /dev/null
if [[ "${1:-}" == install ]]; then
    # `mise install -C / github:sjawhar/knives@<pin>`: puts a knives in the pin's install dir,
    # then lingers as mise does while it rebuilds every tool's shims.
    [[ "$#" == 4 && "$2 $3" == "-C /" && "$4" == github:sjawhar/knives@* ]] || { echo "unexpected mise $*" >&2; exit 99; }
    echo install >> "${STUB_INSTALL_LOG:-/dev/null}"
    if [[ -n "${STUB_INSTALL_FAIL:-}" ]]; then
        echo "mise ERROR GitHub API rate limit exceeded" >&2
        exit 1
    fi
    sleep "${STUB_INSTALL_SLEEP:-0}"
    [[ -d "${MISE_DATA_DIR:?}" ]] || exit 1  # the test ended and removed its directory
    version="${4#github:sjawhar/knives@}"
    bin="${MISE_DATA_DIR:?mise was given no data dir}/installs/github-sjawhar-knives/$version/bin"
    mkdir -p "$bin"
    printf '#!/bin/bash\n[[ "$*" == --version ]] && { echo "knives %s"; exit 0; }\necho "INSTALLED knives $*"\n[[ -t 0 ]] || echo "stdin: $(cat)"\n' "$version" > "$bin/knives.tmp"
    chmod +x "$bin/knives.tmp"
    mv "$bin/knives.tmp" "$bin/knives"
    echo "mise installed it (stdout)"
    sleep "${STUB_INSTALL_LINGER:-0}"
    exit 0
fi
[[ "$*" == "which -C / knives --tool github:sjawhar/knives" ]] || { echo "unexpected mise $*" >&2; exit 99; }
if [[ -n "${STUB_MISE_LOG:-}" ]]; then
    echo call >> "$STUB_MISE_LOG"
fi
if [[ -n "${STUB_WHICH_RC:-}" ]]; then
    exit "$STUB_WHICH_RC"
fi
if [[ -n "${STUB_MISE_SLEEP_ONCE:-}" && ! -e "$STUB_MISE_LOG.slept" ]]; then
    touch "$STUB_MISE_LOG.slept"
    sleep "$STUB_MISE_SLEEP_ONCE"
fi
if [[ -n "${STUB_MISE_SLEEP:-}" ]]; then
    sleep "$STUB_MISE_SLEEP"
fi
if [[ -n "${STUB_PIN_MISSING:-}" ]]; then
    echo "mise ERROR github:sjawhar/knives@2.0.0 is not installed" >&2
    exit 1
fi
echo "${STUB_PINNED:-${MISE_DATA_DIR:?mise was given no data dir}/installs/github-sjawhar-knives/2.0.0/bin/knives}"
"""

PIN_CONFIG = """\
[settings]
minimum_release_age_excludes = [
  "github:sjawhar/knives",
]

[tools]
"github:sjawhar/knives" = "{version}"  # keep equal to the plugin tag
"""

# mise.toml's own form since knives 7.9.5: knives releases only a Linux binary, so the pin is for Linux alone.
LINUX_PIN_CONFIG = """\
[tools]
"github:sjawhar/knives" = {{ version = "{version}", os = ["linux"] }}  # keep equal to the plugin tag
"""

KNIVES = r"""
if [[ "${{1:-}}" == gh && -z "${{STUB_GH_DEPTH:-}}" ]]; then
    STUB_GH_DEPTH=1 exec "$STUB_SHIM" "$@"
fi
if [[ "${{1:-}}" == --nested ]]; then
    echo "NESTED $("$STUB_SHIM" --version)"
    exit 0
fi
echo "{label} knives $*"
if [[ ! -t 0 ]]; then
    echo "stdin: $(cat)"
fi
"""


def write_stub(directory: Path, name: str, body: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(f"#!/bin/bash\nset -euo pipefail\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


class ShimFixture(BoundedTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.stub_dir = self.root / "bin"
        write_stub(self.stub_dir, "mise", MISE_WHICH)
        self.mise_data = self.root / ".mise"
        installs = self.mise_data / "installs" / "github-sjawhar-knives"
        self.stale_dir = installs / "1.0.0" / "bin"
        write_stub(self.stale_dir, "knives", KNIVES.format(label="STALE"))
        write_stub(installs / "2.0.0" / "bin", "knives", KNIVES.format(label="PINNED"))
        (self.root / ".git").mkdir()
        self.env = {
            "HOME": str(self.root),
            "DOTFILES_DIR": str(self.root),
            "MISE_DATA_DIR": str(self.mise_data),
            "STUB_SHIM": str(SHIM),
        }

    def run_shim(
        self,
        *path_dirs: Path,
        args: tuple[str, ...] = ("--version",),
        stdin: str = "",
        extra_env: dict[str, str] | None = None,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Runs the shim with PATH = stub dir, `path_dirs` (SHIM.parent where given), system dirs. A run past
        LOOP_TIMEOUT fails the test: the shim re-entered itself or waited on mise."""
        path = ":".join([str(self.stub_dir), *map(str, path_dirs), "/usr/bin", "/bin"])
        return self.launch(
            [str(SHIM), *args],
            cwd=cwd,
            env={**self.env, "PATH": path, **(extra_env or {})},
            input=stdin,
            timeout=LOOP_TIMEOUT,
        )


class KnivesShim(ShimFixture):
    def test_a_stale_install_dir_on_path_still_reaches_the_pin(self) -> None:
        """An old session's PATH: the shims dir, then the install dir pinned when it started."""
        result = self.run_shim(SHIM.parent, self.stale_dir)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "PINNED knives --version\nstdin: \n")

    def test_a_caller_without_mise_data_dir_gets_the_pin_from_home_mise(self) -> None:
        """A hook harness or unit environment without .bashrc's MISE_DATA_DIR: mise's own
        default data dir is not ~/.mise, so the shim names it for mise as for its own scan."""
        del self.env["MISE_DATA_DIR"]
        result = self.run_shim(SHIM.parent, self.stale_dir)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "PINNED knives --version\nstdin: \n")

    def test_a_path_without_mise_gets_the_pin_through_the_dotfiles_mise(self) -> None:
        """A unit, harness or git credential helper whose PATH has the shims dir but not
        ~/.dotfiles/bin, where mise lives: the shim runs that mise by its path."""
        path = ":".join([str(SHIM.parent), str(self.stale_dir), "/usr/bin", "/bin"])
        result = subprocess.run(
            [str(SHIM), "--version"],
            input="",
            capture_output=True,
            text=True,
            env={**self.env, "DOTFILES_DIR": str(self.root), "PATH": path},
            check=False,
            timeout=LOOP_TIMEOUT,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "PINNED knives --version\nstdin: \n")

    def test_arguments_and_stdin_reach_knives_untouched(self) -> None:
        payload = '{"hook_event_name":"SessionStart","session_id":"s 1"}'
        result = self.run_shim(
            SHIM.parent, args=("hook", "claude-code", "two words", ""), stdin=payload
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, f"PINNED knives hook claude-code two words \nstdin: {payload}\n")

    def test_a_local_build_past_the_shim_wins_over_the_pin(self) -> None:
        local = self.root / "local-build"
        write_stub(local, "knives", KNIVES.format(label="LOCAL"))
        result = self.run_shim(SHIM.parent, local)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "LOCAL knives --version\nstdin: \n")

    def test_a_knives_ahead_of_the_shim_on_path_already_had_its_turn(self) -> None:
        ahead = self.root / "ahead"
        write_stub(ahead, "knives", KNIVES.format(label="AHEAD"))
        result = self.run_shim(ahead, SHIM.parent)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "PINNED knives --version\nstdin: \n")

    def test_a_knives_wrapper_past_the_shim_is_not_a_local_build(self) -> None:
        other_checkout = self.root / "other-checkout" / "shims"
        other_checkout.mkdir(parents=True)
        shutil.copy2(SHIM, other_checkout / "knives")
        alias = self.root / "alias"
        alias.mkdir()
        (alias / "knives").symlink_to(SHIM)
        for name, directory in (
            ("another checkout's copy of the shim", other_checkout),
            ("a symlink to this shim", alias),
        ):
            with self.subTest(wrapper=name):
                result = self.run_shim(SHIM.parent, directory)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "PINNED knives --version\nstdin: \n")

    def test_mises_own_shim_past_the_shim_is_not_a_local_build(self) -> None:
        """mise's shim reads every tool's config before it execs the pin: seconds a call on a
        busy pod (sami-devpods, 2026-12-31: 2.6 to 5.0 s in 7 traced gh calls). The shim reads a
        relative MISE_SHIMS_DIR from /, as it reads a relative shared install dir."""
        linked = self.root / "linked-shims"
        linked.mkdir()
        (linked / "knives").symlink_to(self.stub_dir / "mise")
        named = self.root / "named-shims"
        write_stub(named, "knives", KNIVES.format(label="MISE-SHIM"))
        alias = self.root / "alias-of-named-shims"
        alias.symlink_to(named)
        for name, directory, env in (
            ("a link to mise", linked, {}),
            ("a file in MISE_SHIMS_DIR", named, {"MISE_SHIMS_DIR": str(named)}),
            ("a PATH entry through a link", alias, {"MISE_SHIMS_DIR": str(named)}),
        ):
            with self.subTest(shim=name):
                result = self.run_shim(SHIM.parent, directory, extra_env=env, cwd=self.root)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "PINNED knives --version\nstdin: \n")

    def test_knives_gh_re_entering_through_its_gh_shim_runs(self) -> None:
        """`knives gh` execs shims/gh, which execs `knives gh` again: two entries in one pid."""
        result = self.run_shim(SHIM.parent, args=("gh", "pr", "view"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "PINNED knives gh pr view\nstdin: \n")

    def test_a_pin_that_resolves_back_to_the_shim_fails_loudly_instead_of_looping(self) -> None:
        result = self.run_shim(SHIM.parent, extra_env={"STUB_PINNED": str(SHIM)})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(result.stdout, "")
        self.assertIn("refusing to loop", result.stderr)
        self.assertIn(f"({SHIM})", result.stderr)

    def test_knives_launched_from_inside_knives_starts(self) -> None:
        """The re-entry guard is per process: a child of knives running knives is new."""
        result = self.run_shim(SHIM.parent, args=("--nested",))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "NESTED PINNED knives --version\nstdin: \n")

    def test_a_pin_mise_has_not_installed_fails_loudly(self) -> None:
        result = self.run_shim(SHIM.parent, self.stale_dir, extra_env={"STUB_PIN_MISSING": "1"})
        self.assertEqual(result.returncode, 127, result.stdout)
        self.assertEqual(result.stdout, "")
        self.assertIn("is not installed", result.stderr)
        self.assertIn("mise did not resolve the pinned github:sjawhar/knives", result.stderr)

    def test_on_macos_a_call_with_no_knives_on_path_ends_without_mise(self) -> None:
        """knives releases only a Linux binary, and mise.toml pins it to Linux alone: on macOS mise has no knives
        to find or install, so the shim says so at once and exits 127, as where mise resolves no pin."""
        log = self.root / "mise-calls"
        result = self.run_shim(SHIM.parent, self.stale_dir, extra_env={"OSTYPE": "darwin23", "STUB_MISE_LOG": str(log)})
        self.assertEqual(result.returncode, 127, result.stdout)
        self.assertEqual(result.stdout, "")
        self.assertIn("knives releases only a Linux binary", result.stderr)
        self.assertFalse(log.exists(), "the shim asked mise")

    def test_on_macos_a_local_build_on_path_runs(self) -> None:
        local = self.root / "local-build"
        write_stub(local, "knives", KNIVES.format(label="LOCAL"))
        result = self.run_shim(SHIM.parent, local, extra_env={"OSTYPE": "darwin23"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "LOCAL knives --version\nstdin: \n")


class KnivesShimPinPrecedence(BoundedTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.checkout = self.root / "checkout"
        self.shim = self.checkout / "shims" / "knives"
        self.shim.parent.mkdir(parents=True)
        shutil.copy2(SHIM, self.shim)
        (self.checkout / ".git").mkdir()
        (self.checkout / "mise.toml").write_text(PIN_CONFIG.format(version="2.0.0"), encoding="utf-8")
        self.global_config = self.root / "global.toml"
        self.global_config.write_text('[settings]\nauto_install = false\n', encoding="utf-8")
        system_config = self.root / "system.toml"
        system_config.write_text(PIN_CONFIG.format(version="1.0.0"), encoding="utf-8")
        data = self.root / "mise"
        installs = data / "installs" / "github-sjawhar-knives"
        write_stub(installs / "1.0.0" / "bin", "knives", 'echo "knives 1.0.0"')
        self.pinned = write_stub(installs / "2.0.0" / "bin", "knives", 'echo "knives 2.0.0"')
        self.stub_mise = self.root / "bin" / "mise"
        write_executable(self.stub_mise, f"#!{sys.executable}\n" + """\
import os
import sys
import tomllib
from pathlib import Path

tool = "github:sjawhar/knives"
requested = sys.argv[-1]
Path(os.environ["STUB_MISE_LOG"]).write_text(f"{os.environ['MISE_GLOBAL_CONFIG_FILE']}\\n{requested}\\n")
assert sys.argv[1:-1] == ["which", "-C", "/", "knives", "--tool"]
assert requested == tool or requested.startswith(f"{tool}@")
pin = requested[len(tool) + 1:] if requested != tool else ""
if not pin:
    for config in ("MISE_GLOBAL_CONFIG_FILE", "MISE_SYSTEM_CONFIG_FILE"):
        tools = tomllib.loads(Path(os.environ[config]).read_text()).get("tools", {})
        value = tools.get(tool)
        pin = value.get("version") if isinstance(value, dict) else value
        if pin:
            break
if not pin:
    sys.exit("mise found no Knives pin")
if pin == "2.0.0" and (alternate := os.environ.get("STUB_ALTERNATE_INSTALL")):
    print(alternate)
else:
    print(Path(os.environ["MISE_DATA_DIR"]) / "installs" / "github-sjawhar-knives" / pin / "bin" / "knives")
""")
        self.mise_log = self.root / "mise-called"
        self.env = {
            "HOME": str(self.root),
            "PATH": f"{self.stub_mise.parent}:{self.shim.parent}:/usr/bin:/bin",
            "MISE_DATA_DIR": str(data),
            "MISE_GLOBAL_CONFIG_FILE": str(self.global_config),
            "MISE_SYSTEM_CONFIG_FILE": str(system_config),
            "STUB_MISE_LOG": str(self.mise_log),
        }

    def assert_version(self, version: str, *, uses_mise: bool = False, **env: str) -> None:
        result = self.launch([str(self.shim), "--version"], env={**self.env, **env})
        self.assertEqual((result.returncode, result.stdout), (0, f"knives {version}\n"), result.stderr)
        self.assertEqual(self.mise_log.exists(), uses_mise)

    def test_box_uses_dotfiles_dir_pin_before_system_pin(self) -> None:
        other = self.root / "other-checkout"
        other.mkdir()
        (other / ".git").write_text("gitdir: ../checkout/.git/worktrees/other\n", encoding="utf-8")
        shutil.copy2(self.checkout / "mise.toml", other / "mise.toml")
        (self.checkout / "mise.toml").write_text(PIN_CONFIG.format(version="1.0.0"), encoding="utf-8")
        self.assert_version("2.0.0", AGENTBOX_BOX="agentbox-test", DOTFILES_DIR=str(other))

    def test_uses_shim_checkout_when_dotfiles_dir_is_unset(self) -> None:
        self.assert_version("2.0.0")

    def test_box_uses_shim_checkout_over_baked_snapshot(self) -> None:
        image = self.root / "image-dotfiles"
        image.mkdir()
        (image / "mise.toml").write_text(PIN_CONFIG.format(version="1.0.0"), encoding="utf-8")
        self.assert_version("2.0.0", AGENTBOX_BOX="agentbox-test", DOTFILES_DIR=str(image))

    def test_host_keeps_global_pin_over_checkout_pin(self) -> None:
        self.global_config.write_text(PIN_CONFIG.format(version="1.0.0"), encoding="utf-8")
        self.assert_version("1.0.0", DOTFILES_DIR=str(self.checkout))

    def test_box_keeps_global_pin_when_dotfiles_dir_names_the_image(self) -> None:
        image = self.root / "image-dotfiles"
        image.mkdir()
        (image / "mise.toml").write_text(PIN_CONFIG.format(version="2.0.0"), encoding="utf-8")
        self.global_config.write_text(PIN_CONFIG.format(version="1.0.0"), encoding="utf-8")
        self.assert_version("1.0.0", AGENTBOX_BOX="agentbox-test", DOTFILES_DIR=str(image))

    def test_box_without_checkout_pin_still_asks_mise(self) -> None:
        (self.checkout / ".git").rmdir()
        image = self.root / "image-dotfiles"
        image.mkdir()
        (image / "mise.toml").write_text("[tools]\n", encoding="utf-8")
        self.assert_version("1.0.0", uses_mise=True, AGENTBOX_BOX="agentbox-test", DOTFILES_DIR=str(image))

    def test_host_leaves_table_form_global_pin_to_mise(self) -> None:
        self.global_config.write_text('[tools."github:sjawhar/knives"]\nversion = "1.0.0"\n', encoding="utf-8")
        self.assert_version("1.0.0", uses_mise=True, DOTFILES_DIR=str(self.checkout))

    def test_box_mise_lookup_keeps_global_settings_and_uses_checkout_version(self) -> None:
        image_bin = self.root / "image-dotfiles" / "bin"
        image_bin.mkdir(parents=True)
        shutil.copy2(self.stub_mise, image_bin / "mise")
        alternate = self.pinned.rename(self.root / "alternate-knives")
        self.assert_version(
            "2.0.0", uses_mise=True, AGENTBOX_BOX="agentbox-test", DOTFILES_DIR=str(image_bin.parent),
            PATH=f"{self.shim.parent}:/usr/bin:/bin", STUB_ALTERNATE_INSTALL=str(alternate),
        )
        self.assertEqual(
            self.mise_log.read_text(encoding="utf-8"), f"{self.global_config}\ngithub:sjawhar/knives@2.0.0\n"
        )


class KnivesShimWithoutMise(ShimFixture):
    """The pin in mise's global config names an installed version: the shim execs it from the
    install dir, so a mise that hangs or errors at call time (a reinstall's window, a lock, a
    loaded box: 2026-11-03 ~00:3x-01:00Z) does not take knives and every gh call down with it."""

    def setUp(self) -> None:
        super().setUp()
        self.mise_log = self.root / "mise-calls"
        self.write_pin("2.0.0")

    def write_pin(self, version: str) -> None:
        config = self.root / ".config" / "mise" / "config.toml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(PIN_CONFIG.format(version=version), encoding="utf-8")

    def mise_calls(self) -> int:
        if not self.mise_log.exists():
            return 0
        return len(self.mise_log.read_text(encoding="utf-8").splitlines())

    def run_pinned(self, **stub_env: str) -> subprocess.CompletedProcess[str]:
        return self.run_shim(
            SHIM.parent,
            self.stale_dir,
            extra_env={"STUB_MISE_LOG": str(self.mise_log), **stub_env},
        )

    def test_a_hanging_mise_with_the_pin_installed_still_runs_knives(self) -> None:
        result = self.run_pinned(STUB_MISE_SLEEP="60")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "PINNED knives --version\nstdin: \n")
        self.assertEqual(self.mise_calls(), 0)

    def test_a_failing_mise_with_the_pin_installed_still_runs_knives(self) -> None:
        result = self.run_pinned(STUB_PIN_MISSING="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "PINNED knives --version\nstdin: \n")
        self.assertEqual(self.mise_calls(), 0)

    def test_the_linux_only_pin_runs_without_mise(self) -> None:
        """Linux, knives installed: mise.toml's own form of the pin, { version = "<pin>", os = ["linux"] }
        (knives releases only a Linux binary), is read as a plain version string is."""
        config = self.root / ".config" / "mise" / "config.toml"
        config.write_text(LINUX_PIN_CONFIG.format(version="2.0.0"), encoding="utf-8")
        result = self.run_pinned(STUB_PIN_MISSING="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "PINNED knives --version\nstdin: \n")
        self.assertEqual(self.mise_calls(), 0)

    def test_the_two_table_shapes_of_mise_toml_run_without_mise_and_any_other_table_asks_mise(self) -> None:
        """{ version = "<pin>" } and { version = "<pin>", os = ["linux"] } are read as the pin; any other table (more
        than one os, another os, a single-quoted os, a field past os) goes to mise, as every table did on main."""
        config = self.root / ".config" / "mise" / "config.toml"
        for pin, read in (
            ('{ version = "2.0.0" }', True),
            ('{version="2.0.0",os=["linux",]}', True),
            ('{ version = "2.0.0", os = ["macos", "linux"] }', False),
            ('{ version = "2.0.0", os = ["macos"] }', False),
            ('{ version = "2.0.0", os = [\'"linux"\'] }', False),
            ("{ version = \"2.0.0\", os = ['linux'] }", False),
            ('{ version = "2.0.0", os = ["linux"], bump = false }', False),
        ):
            with self.subTest(pin=pin):
                self.mise_log.unlink(missing_ok=True)
                config.write_text(f'[tools]\n"github:sjawhar/knives" = {pin}\n', encoding="utf-8")
                result = self.run_pinned()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "PINNED knives --version\nstdin: \n")
                self.assertEqual(self.mise_calls(), 0 if read else 1)

    def test_on_macos_an_installed_pin_does_not_run(self) -> None:
        """On macOS only a knives on PATH runs: an install dir there could hold only a Linux binary."""
        result = self.run_pinned(OSTYPE="darwin23")
        self.assertEqual(result.returncode, 127, result.stdout)
        self.assertEqual(result.stdout, "")
        self.assertIn("knives releases only a Linux binary", result.stderr)
        self.assertEqual(self.mise_calls(), 0)

    def test_the_pin_of_this_repository_s_mise_toml_runs_without_mise(self) -> None:
        """The line mise.toml holds now, in whatever form it has: a form the shim cannot read sends every knives
        and gh call to mise."""
        with (DOTFILES / "mise.toml").open("rb") as config:
            tools = cast(dict[str, object], tomllib.load(config)["tools"])
        pin = tools["github:sjawhar/knives"]
        version = str(cast(dict[str, object], pin)["version"]) if isinstance(pin, dict) else str(pin)
        write_stub(self.mise_data / "installs" / "github-sjawhar-knives" / version / "bin", "knives",
                   KNIVES.format(label="REPOSITORY-PIN"))
        config = self.root / ".config" / "mise" / "config.toml"
        shutil.copy2(DOTFILES / "mise.toml", config)
        result = self.run_pinned(STUB_PIN_MISSING="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "REPOSITORY-PIN knives --version\nstdin: \n")
        self.assertEqual(self.mise_calls(), 0)

    def test_the_pin_installed_only_in_mises_default_data_dir_runs(self) -> None:
        """A `mise install` run without .bashrc's MISE_DATA_DIR puts the pin in
        ~/.local/share/mise; the shim looks there too."""
        default_bin = self.root / ".local/share/mise/installs/github-sjawhar-knives/3.0.0/bin"
        write_stub(default_bin, "knives", KNIVES.format(label="DEFAULT-DIR"))
        self.write_pin("3.0.0")
        result = self.run_pinned(STUB_PIN_MISSING="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "DEFAULT-DIR knives --version\nstdin: \n")

    def test_the_pin_installed_only_in_a_shared_install_dir_runs_without_mise(self) -> None:
        """An image keeps its tools in MISE_SHARED_INSTALL_DIRS (/opt/mise/installs), outside the
        session's data dir; mise finds them there, and so does the shim. A relative entry is read
        from /, as the `mise which -C /` the shim runs reads it (mise 2026.8.12 reads one from its
        working directory, and -C / makes that /)."""
        shared = self.root / "image-installs"
        write_stub(shared / "github-sjawhar-knives/3.0.0/bin", "knives", KNIVES.format(label="SHARED"))
        self.write_pin("3.0.0")
        for name, setting in (
            ("absolute", f"{self.root / 'no-such-dir'}:{shared}"),
        ):
            with self.subTest(setting=name):
                result = self.run_shim(
                    SHIM.parent,
                    self.stale_dir,
                    extra_env={"STUB_MISE_LOG": str(self.mise_log), "STUB_PIN_MISSING": "1",
                               "MISE_SHARED_INSTALL_DIRS": setting},
                    cwd=self.root,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "SHARED knives --version\nstdin: \n")
                self.assertEqual(self.mise_calls(), 0)

    def test_a_stale_shared_install_dir_on_path_still_reaches_the_pin(self) -> None:
        """However the setting or the PATH entry spells the dir."""
        shared = self.root / "image-installs"
        stale = write_stub(shared / "github-sjawhar-knives/1.0.0/bin", "knives", KNIVES.format(label="STALE")).parent
        link = self.root / "link-to-installs"
        link.symlink_to(shared)
        for name, setting, entry in (
            ("as set", str(shared), stale),
            ("through a link", str(link), stale),
            ("a PATH entry through a link", str(shared), link / "github-sjawhar-knives/1.0.0/bin"),
        ):
            with self.subTest(spelling=name):
                result = self.run_shim(
                    SHIM.parent,
                    entry,
                    extra_env={"STUB_MISE_LOG": str(self.mise_log), "MISE_SHARED_INSTALL_DIRS": setting},
                    cwd=self.root,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "PINNED knives --version\nstdin: \n")
                self.assertEqual(self.mise_calls(), 0)

    def test_a_stale_install_dir_on_path_reaches_the_pin_however_mise_data_dir_is_spelled(self) -> None:
        link = self.root / "link-to-data"
        link.symlink_to(self.mise_data)
        for name, setting in (("through a link", str(link)),):
            with self.subTest(spelling=name):
                result = self.run_pinned(MISE_DATA_DIR=setting)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "PINNED knives --version\nstdin: \n")
                self.assertEqual(self.mise_calls(), 0)

    def test_a_path_mise_resolved_once_is_reused_when_mise_later_fails(self) -> None:
        elsewhere = self.root / "elsewhere"
        write_stub(elsewhere, "knives", KNIVES.format(label="RESOLVED"))
        self.write_pin("4.0.0")
        first = self.run_pinned(STUB_PINNED=str(elsewhere / "knives"))
        self.assertEqual(first.stdout, "RESOLVED knives --version\nstdin: \n", first.stderr)
        second = self.run_pinned(STUB_PIN_MISSING="1")
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(second.stdout, "RESOLVED knives --version\nstdin: \n")
        self.assertEqual(self.mise_calls(), 1)

    def test_a_mise_that_times_out_once_is_retried(self) -> None:
        self.write_pin("4.0.0")
        result = self.run_pinned(STUB_MISE_SLEEP_ONCE="60", DOTFILES_KNIVES_MISE_TIMEOUT="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "PINNED knives --version\nstdin: \n")
        self.assertEqual(self.mise_calls(), 2)

    def test_a_missing_pin_names_every_path_tried(self) -> None:
        self.write_pin("4.0.0")
        result = self.run_pinned(
            STUB_MISE_SLEEP="60", DOTFILES_KNIVES_MISE_TIMEOUT="1", STUB_INSTALL_FAIL="1"
        )
        self.assertEqual(result.returncode, 127, result.stdout)
        self.assertEqual(result.stdout, "")
        self.assertEqual(self.mise_calls(), 2)
        self.assertIn("knives 4.0.0", result.stderr)
        self.assertIn("timed out", result.stderr)
        for tried in (
            self.mise_data / "installs/github-sjawhar-knives/4.0.0/bin/knives",
            self.root / ".local/share/mise/installs/github-sjawhar-knives/4.0.0/bin/knives",
            self.root / ".cache/dotfiles-knives-shim/4.0.0",
        ):
            self.assertIn(str(tried), result.stderr)
        self.assertIn("could not install it", result.stderr)

    def test_a_mise_which_that_exits_124_at_once_did_not_time_out(self) -> None:
        """mise can exit 124 itself; only a call that lasted the whole timeout timed out."""
        self.write_pin("4.0.0")
        result = self.run_pinned(STUB_WHICH_RC="124", DOTFILES_KNIVES_MISE_TIMEOUT="2", STUB_INSTALL_FAIL="1")
        self.assertEqual(result.returncode, 127, result.stdout)
        self.assertEqual(self.mise_calls(), 2)
        self.assertIn("attempt 1 exited 124", result.stderr)
        self.assertNotIn("timed out", result.stderr)

    def test_a_mise_timeout_of_19_digits_is_the_default(self) -> None:
        """DOTFILES_KNIVES_MISE_TIMEOUT has at most 9 digits; a longer value is the default. Bash
        reads 2^63 as a negative number, so every 124 would read as a timeout."""
        self.write_pin("4.0.0")
        result = self.run_pinned(
            STUB_WHICH_RC="124", DOTFILES_KNIVES_MISE_TIMEOUT="9223372036854775808", STUB_INSTALL_FAIL="1"
        )
        self.assertEqual(result.returncode, 127, result.stdout)
        self.assertEqual(self.mise_calls(), 2)
        self.assertIn("attempt 1 exited 124", result.stderr)
        self.assertNotIn("timed out", result.stderr)


class KnivesShimInstallsANewPin(ShimFixture):
    """mise.toml pins a knives no install dir holds yet (2026-11-03: 3.2.2 on sami-leanperf,
    3.2.3 on sami-rocqperf): the shim installs that version under the data dir's
    .dotfiles-install.lock, the lock the tools steps hold around their own `mise install`, and
    runs it, so gh keeps working without a person running `mise install`."""

    PIN = "5.0.0"

    def setUp(self) -> None:
        super().setUp()
        self.install_log = self.root / "mise-installs"
        config = self.root / ".config" / "mise" / "config.toml"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(PIN_CONFIG.format(version=self.PIN), encoding="utf-8")

    def installs(self) -> int:
        if not self.install_log.exists():
            return 0
        return len(self.install_log.read_text(encoding="utf-8").splitlines())

    def run_new_pin(self, stdin: str = "", **stub_env: str) -> subprocess.CompletedProcess[str]:
        return self.run_shim(
            SHIM.parent,
            self.stale_dir,
            args=("gh", "pr", "view"),
            stdin=stdin,
            extra_env={
                "STUB_PIN_MISSING": "1",
                "STUB_GH_DEPTH": "1",
                "STUB_INSTALL_LOG": str(self.install_log),
                **stub_env,
            },
        )

    def test_the_new_pin_is_installed_and_run_with_stdin_and_stdout_untouched(self) -> None:
        result = self.run_new_pin(stdin="payload")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "INSTALLED knives gh pr view\nstdin: payload\n")
        self.assertEqual(self.installs(), 1)
        self.assertIn(f"knives {self.PIN} (pinned in", result.stderr)
        log = self.root / ".cache" / "dotfiles-knives-shim" / f"install-{self.PIN}.log"
        self.assertIn("mise installed it (stdout)", log.read_text(encoding="utf-8"))

        again = self.run_new_pin()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(again.stdout, "INSTALLED knives gh pr view\nstdin: \n")
        self.assertEqual(again.stderr, "")
        self.assertEqual(self.installs(), 1)

    def test_calls_at_the_same_time_install_once(self) -> None:
        path = ":".join([str(self.stub_dir), str(SHIM.parent), "/usr/bin", "/bin"])
        env = {
            **self.env,
            "PATH": path,
            "STUB_PIN_MISSING": "1",
            "STUB_INSTALL_LOG": str(self.install_log),
            "STUB_INSTALL_SLEEP": "2",
        }
        calls = [
            subprocess.Popen(
                [str(SHIM), "status"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            for _ in range(8)
        ]
        for call in calls:
            stdout, stderr = call.communicate(timeout=LOOP_TIMEOUT)
            self.assertEqual(call.returncode, 0, stderr)
            self.assertEqual(stdout, "INSTALLED knives status\nstdin: \n")
        self.assertEqual(self.installs(), 1)

    def test_knives_runs_once_in_place_while_mise_still_rebuilds_its_shims(self) -> None:
        """After the install mise rebuilds every tool's shims, minutes on a loaded box; the
        call runs knives without waiting for that, and leaves mise running."""
        result = self.run_new_pin(STUB_INSTALL_LINGER="30")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "INSTALLED knives gh pr view\nstdin: \n")
        self.assertEqual(self.installs(), 1)

    def test_an_install_that_puts_nothing_in_place_in_time_fails(self) -> None:
        result = self.run_new_pin(STUB_INSTALL_SLEEP="30", DOTFILES_KNIVES_INSTALL_TIMEOUT="1")
        self.assertEqual(result.returncode, 127, result.stdout)
        self.assertIn("had not put knives 5.0.0 in place after 1s", result.stderr)

    def test_a_failed_install_fails_loudly_and_is_not_retried_at_once(self) -> None:
        result = self.run_new_pin(STUB_INSTALL_FAIL="1")
        self.assertEqual(result.returncode, 127, result.stdout)
        self.assertEqual(result.stdout, "")
        self.assertIn("exited 1", result.stderr)
        self.assertIn("rate limit exceeded", result.stderr)
        self.assertIn(f"Run `mise install github:sjawhar/knives@{self.PIN}`", result.stderr)

        again = self.run_new_pin(STUB_INSTALL_FAIL="1")
        self.assertEqual(again.returncode, 127, again.stdout)
        self.assertIn("not trying again for 60 s", again.stderr)
        self.assertEqual(self.installs(), 1)

    def test_the_linux_only_pin_of_mise_toml_is_installed_and_run(self) -> None:
        """Linux, no knives installed yet: mise.toml's own form of the pin,
        { version = "<pin>", os = ["linux"] }, is installed and run as a plain version string is."""
        config = self.root / ".config" / "mise" / "config.toml"
        config.write_text(LINUX_PIN_CONFIG.format(version=self.PIN), encoding="utf-8")
        result = self.run_new_pin(stdin="payload")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "INSTALLED knives gh pr view\nstdin: payload\n")
        self.assertEqual(self.installs(), 1)

    def test_on_macos_the_shim_installs_nothing(self) -> None:
        """macOS: mise.toml pins knives to Linux alone, and knives releases no macOS binary, so the shim does
        not start a `mise install`; it exits 127 at once and says why."""
        config = self.root / ".config" / "mise" / "config.toml"
        config.write_text(LINUX_PIN_CONFIG.format(version=self.PIN), encoding="utf-8")
        result = self.run_new_pin(OSTYPE="darwin23")
        self.assertEqual(result.returncode, 127, result.stdout)
        self.assertEqual(result.stdout, "")
        self.assertIn("knives releases only a Linux binary", result.stderr)
        self.assertEqual(self.installs(), 0)

    def test_a_knives_call_under_the_install_does_not_install(self) -> None:
        """A knives call under a `mise install` that runs under the lock (DOTFILES_INSTALL_LOCK_HELD
        set) exits 127: it does not install and does not wait on that lock."""
        result = self.run_new_pin(DOTFILES_INSTALL_LOCK_HELD="1")
        self.assertEqual(result.returncode, 127, result.stdout)
        self.assertEqual(self.installs(), 0)

    def test_an_install_timeout_of_19_digits_is_the_default_wait(self) -> None:
        """DOTFILES_KNIVES_INSTALL_TIMEOUT has at most 9 digits; a longer value is the default wait,
        300 s. Bash reads 2^63 as a negative number, which would end the wait at once. The test
        holds the lock until the shim prints the wait it uses, then lets go of it; the shim then
        installs the pin and runs it."""
        lock = self.mise_data / ".dotfiles-install.lock"
        stderr_path = self.root / "shim.stderr"
        env = {
            **self.env,
            "PATH": ":".join([str(self.stub_dir), str(SHIM.parent), "/usr/bin", "/bin"]),
            "STUB_PIN_MISSING": "1",
            "STUB_INSTALL_LOG": str(self.install_log),
            "DOTFILES_KNIVES_INSTALL_TIMEOUT": "9223372036854775808",
        }
        with lock.open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with stderr_path.open("w") as stderr:
                call = subprocess.Popen(
                    [str(SHIM), "status"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=stderr,
                    text=True,
                    env=env,
                )
            try:
                deadline = time.monotonic() + LOOP_TIMEOUT
                while "waiting up to" not in stderr_path.read_text(encoding="utf-8"):
                    if call.poll() is not None or time.monotonic() > deadline:
                        break
                    time.sleep(0.05)
                waiting = stderr_path.read_text(encoding="utf-8")
            except BaseException:
                call.kill()
                call.communicate()
                raise
        try:
            stdout, _ = call.communicate(timeout=LOOP_TIMEOUT)
        except subprocess.TimeoutExpired:
            call.kill()
            call.communicate()
            self.fail(f"shims/knives was still running {LOOP_TIMEOUT}s after the lock was free")
        self.assertIn("is held by another install; waiting up to 300s for it", waiting)
        self.assertEqual(call.returncode, 0, stderr_path.read_text(encoding="utf-8"))
        self.assertEqual(stdout, "INSTALLED knives status\nstdin: \n")
        self.assertEqual(self.installs(), 1)


if __name__ == "__main__":
    unittest.main()
