from __future__ import annotations

import shutil
from pathlib import Path
from typing import final, override

from bounded_launch import BoundedTestCase, write_executable

DOTFILES = Path(__file__).resolve().parents[2]


@final
class EnvoyShimTest(BoundedTestCase):
    config: Path = Path()
    shim: Path = Path()
    command: Path = Path()
    env: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        super().setUp()
        checkout = self.root / "dotfiles"
        (checkout / "shims").mkdir(parents=True)
        self.config = checkout / "mise.toml"
        self.config.touch()
        self.shim = checkout / "shims" / "envoy"
        if (DOTFILES / "shims/envoy").exists():
            _ = shutil.copy2(DOTFILES / "shims/envoy", self.shim)
        self.command = self.root / "bin/envoy"
        self.command.parent.mkdir()
        self.command.symlink_to(self.shim)
        pinned = write_executable(self.root / "installed/bin/envoy", """#!/bin/bash
printf '%s\n' "$@"
/bin/cat
if [[ -n "${TEST_ENVOY_STDERR:-}" ]]; then
    printf '%s\\n' "$TEST_ENVOY_STDERR" >&2
fi
exit 75
""")
        _ = write_executable(self.root / "bin/mise", """#!/bin/bash
/bin/cat >/dev/null
[[ $MISE_GLOBAL_CONFIG_FILE == "$TEST_CONFIG" ]] || exit 99
case "$*" in
    'which -C / envoy --tool envoy')
        [[ -x "$TEST_BINARY" ]] || exit 1
        printf '%s\n' "$TEST_BINARY"
        ;;
    'install -C / envoy')
        echo "mise downloading envoy" >&2
        if [[ ! -f "${TEST_ARCHIVE:-}" ]]; then
            echo "mise could not install envoy: archive unavailable" >&2
            exit 1
        fi
        mv -- "$TEST_ARCHIVE" "$TEST_BINARY" || exit 1
        echo "mise installed envoy"
        ;;
    *) exit 99 ;;
esac
""")
        self.env = {
            "HOME": str(self.root),
            "PATH": f"{self.command.parent}:/usr/bin:/bin",
            "TEST_BINARY": str(pinned),
            "TEST_CONFIG": str(self.config),
        }

    def test_link_resolves_the_checkout_pin_and_passes_stdin_and_status(self) -> None:
        self.assertTrue(self.shim.is_file(), "the Envoy shim must exist")
        args = ["session", "send", "11111111-1111-4111-8111-111111111111", "--message-file", "-"]
        result = self.launch([str(self.command), *args], cwd=self.root, env=self.env, input="two\nlines\n")
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [*args, "two", "lines"])

    def test_installs_the_checkout_pin_on_first_use(self) -> None:
        pinned = Path(self.env["TEST_BINARY"])
        archive = pinned.rename(self.root / "archived-envoy")
        env = {**self.env, "TEST_ARCHIVE": str(archive), "TEST_ENVOY_STDERR": "Envoy diagnostic"}
        args = ["session", "send", "11111111-1111-4111-8111-111111111111", "--message-file", "-"]
        result = self.launch([str(self.command), *args], cwd=self.root, env=env, input="first call\n")
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [*args, "first call"])
        self.assertEqual(result.stderr, "Envoy diagnostic\n")
        self.assertTrue(pinned.is_file())

    def test_reports_the_first_use_install_error(self) -> None:
        Path(self.env["TEST_BINARY"]).unlink()
        result = self.launch([str(self.command), "--version"], cwd=self.root, env=self.env)
        self.assertEqual(result.returncode, 127, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("mise could not install envoy: archive unavailable", result.stderr)

    def test_rejects_resolution_to_the_shim_itself(self) -> None:
        self.assertTrue(self.shim.is_file(), "the Envoy shim must exist")
        result = self.launch([str(self.command), "--version"], cwd=self.root,
                             env={**self.env, "TEST_BINARY": str(self.command)}, timeout=5)
        self.assertEqual(result.returncode, 127, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("mise install envoy", result.stderr)
