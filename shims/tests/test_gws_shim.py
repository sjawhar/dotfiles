#!/usr/bin/env python3
"""Regression tests for the gws package-wrapper shim, which serves gws and, through the link shims/gwscli, gwscli; and
for installers/gwscli.sh's refusal of a gwscli binary other than the pinned one.

Each shim test builds a miniature dotfiles layout so the shim resolves its package relative to its own location. A
stand-in real gws and gwscli follow the shims on PATH: they prove a missing package cannot fall through to Application
Default Credentials or another identity, while the package wrapper still receives the original environment and
arguments.

Each installer test runs a copy of the installer and lib.sh in a miniature dotfiles directory, with a HOME of the
test's own and a stand-in curl first on PATH, so no test reaches the network. The other bytes it offers are a script
that prints the pinned version, so only the SHA-256 check stands between them and bin/gwscli.
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import unittest
from pathlib import Path
from typing import override

from bounded_launch import ROOT, BoundedTestCase, write_executable

SOURCE_SHIM = ROOT / "shims" / "gws"
SOURCE_LINK = ROOT / "shims" / "gwscli"
INSTALLER = ROOT / "installers" / "gwscli.sh"
LIB = ROOT / "installers" / "lib.sh"
# Only Linux x86_64 has a pinned gwscli; elsewhere the installer installs nothing.
PINNED_PLATFORM = platform.system() == "Linux" and platform.machine() == "x86_64"
# The package wrappers print which one ran and the arguments they got, one bracketed word each.
PACKAGE_STUB = '#!/bin/bash\n# gws-accounts-wrapper\nprintf "%s" "{name}"; printf " [%s]" "$@"; printf "\\n"\n'
# A package gws wrapper that fails as gws-accounts does with no account, after it checks the loop guard arrived as set.
PACKAGE_GWS_GUARD_STUB = """#!/bin/bash
# gws-accounts-wrapper
if [[ "${GWS_ACCOUNTS_HANDED:-}" != "1234 /tmp/real-gws" ]]; then
  echo "loop guard changed" >&2
  exit 2
fi
echo "gws-accounts: no account selected" >&2
exit 1
"""
# A curl that records its arguments and writes $IMPOSTOR to its -o file.
CURL_STUB = r"""#!/bin/bash
printf '%s\n' "$*" >> "$CURL_CALLS"
while (( $# )); do
  if [[ "$1" == -o ]]; then printf '%s' "$IMPOSTOR" > "$2"; shift; fi
  shift
done
"""


def installer_value(name: str, pattern: str) -> str:
    """The value installers/gwscli.sh gives NAME, so these tests do not pin it a second time."""
    found = re.search(rf"^{name}=({pattern})$", INSTALLER.read_text(encoding="utf-8"), re.MULTILINE)
    if found is None:
        raise AssertionError(f"{INSTALLER} sets no {name}")
    return found.group(1)


class GwsShim(BoundedTestCase):
    dotfiles: Path = Path()
    shims: Path = Path()
    real_gws_dir: Path = Path()
    plugin_dir: Path = Path()
    package_bin: Path = Path()
    env: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        super().setUp()
        self.dotfiles = self.root / "dotfiles"
        self.shims = self.dotfiles / "shims"
        self.shims.mkdir(parents=True)
        shim = self.shims / "gws"
        if SOURCE_SHIM.is_symlink():
            os.symlink(os.readlink(SOURCE_SHIM), shim)
        else:
            _ = shutil.copy2(SOURCE_SHIM, shim)
        os.symlink(os.readlink(SOURCE_LINK), self.shims / "gwscli")

        self.real_gws_dir = self.root / "real-gws"
        _ = write_executable(self.real_gws_dir / "gws", '#!/bin/bash\necho "REAL-GWS-STUB"\n')
        _ = write_executable(self.real_gws_dir / "gwscli", '#!/bin/bash\necho "REAL-GWSCLI-STUB"\n')
        self.plugin_dir = self.dotfiles / "omp/plugins"
        self.package_bin = self.plugin_dir / "node_modules/gws-accounts/bin"
        self.env = {"PATH": f"{self.shims}:{self.real_gws_dir}:/usr/bin:/bin"}

    def run_shim(self, argv: list[str], extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        result: subprocess.CompletedProcess[str] = self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
            argv, cwd=self.root, env={**self.env, **(extra_env or {})}
        )
        return result

    def run_gws(self, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        return self.run_shim(["gws", "drive", "about", "get"], extra_env)

    def assert_missing_package_failure(self, result: subprocess.CompletedProcess[str], name: str = "gws") -> None:
        said = result.stdout + result.stderr
        self.assertEqual(result.returncode, 127, said)
        self.assertEqual(len(result.stderr.splitlines()), 1, said)
        self.assertTrue(result.stderr.startswith("gws-accounts: wrapper missing at "), said)
        self.assertIn(f"omp/plugins/node_modules/gws-accounts/bin/{name}", result.stderr)
        self.assertIn("bun install", result.stderr)
        self.assertNotIn("REAL-GWS", result.stdout)
        self.assertNotIn("REAL-GWS", result.stderr)

    def install_package_wrapper(self) -> None:
        _ = write_executable(self.package_bin / "gws", PACKAGE_GWS_GUARD_STUB)

    def test_present_package_executes_accounts_wrapper_without_changing_loop_guard(self) -> None:
        self.install_package_wrapper()

        result = self.run_gws({"GWS_ACCOUNTS_HANDED": "1234 /tmp/real-gws"})

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("gws-accounts: no account selected", result.stderr)
        self.assertNotIn("REAL-GWS-STUB", result.stdout)

    def test_missing_package_fails_loudly_without_running_real_gws(self) -> None:
        self.plugin_dir.mkdir(parents=True)

        self.assert_missing_package_failure(self.run_gws())

    def test_missing_plugin_directory_fails_loudly_without_running_real_gws(self) -> None:
        self.assert_missing_package_failure(self.run_gws())

    def test_gwscli_executes_the_packages_gwscli_wrapper_with_its_arguments_unchanged(self) -> None:
        # Both package wrappers are there, so a shim that ran bin/gws for gwscli fails too.
        for name in ("gws", "gwscli"):
            _ = write_executable(self.package_bin / name, PACKAGE_STUB.format(name=f"PACKAGE-{name.upper()}-STUB"))

        result = self.run_shim(["gwscli", "gmail", "list_labels", "--label=Inbox and more", ""])

        self.assertEqual(
            (result.returncode, result.stdout, result.stderr),
            (0, "PACKAGE-GWSCLI-STUB [gmail] [list_labels] [--label=Inbox and more] []\n", ""),
        )

    def test_gwscli_with_its_package_wrapper_missing_fails_loudly_without_running_real_gwscli(self) -> None:
        cases = {
            "no plugin directory": lambda: None,
            "no package": lambda: self.plugin_dir.mkdir(parents=True),
            "a package that ships bin/gws alone": self.install_package_wrapper,
        }
        for case, arrange in cases.items():
            with self.subTest(case):
                shutil.rmtree(self.plugin_dir, ignore_errors=True)
                arrange()

                self.assert_missing_package_failure(self.run_shim(["gwscli", "gmail", "list_labels"]), "gwscli")

    def test_another_name_for_the_shim_is_refused(self) -> None:
        self.install_package_wrapper()
        os.symlink("gws", self.shims / "gwsx")

        result = self.run_shim(["gwsx", "drive", "about", "get"])

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "gws-accounts: this shim runs as gws or gwscli, not as gwsx\n")
        self.assertEqual(result.stdout, "")


@unittest.skipUnless(PINNED_PLATFORM, "installers/gwscli.sh pins a binary for Linux x86_64 alone")
class GwscliInstaller(BoundedTestCase):
    sha256: str = ""
    dotfiles: Path = Path()
    kept: Path = Path()
    link: Path = Path()
    curl_calls: Path = Path()
    impostor: str = ""
    env: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        version = installer_value("VERSION", r"[0-9.]+")
        self.sha256 = installer_value("SHA256_LINUX_X86_64", r"[0-9a-f]{64}")
        self.dotfiles = self.root / "dotfiles"
        (self.dotfiles / "installers").mkdir(parents=True)
        for source in (INSTALLER, LIB):
            _ = shutil.copy2(source, self.dotfiles / "installers" / source.name)
        self.kept = self.home / ".local/share/gwscli" / version / "gwscli"
        self.link = self.dotfiles / "bin" / "gwscli"
        # Other bytes that pass every check but the SHA-256: they print the pinned version.
        self.impostor = f"#!/bin/sh\necho 'gwscli version {version}'\n"
        self.curl_calls = self.root / "curl-calls"
        stubs = self.root / "stubs"
        _ = write_executable(stubs / "curl", CURL_STUB)
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{stubs}:/usr/bin:/bin",
            "DOTFILES_DIR": str(self.dotfiles),
            "TMPDIR": str(self.tmpdir),
            "CURL_CALLS": str(self.curl_calls),
            "IMPOSTOR": self.impostor,
        }

    def run_installer(self) -> subprocess.CompletedProcess[str]:
        result: subprocess.CompletedProcess[str] = self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
            ["bash", "installers/gwscli.sh"], cwd=self.dotfiles, env=self.env
        )
        return result

    def curl_calls_made(self) -> list[str]:
        return self.curl_calls.read_text(encoding="utf-8").splitlines() if self.curl_calls.exists() else []

    def test_a_kept_file_of_other_bytes_is_refused_and_left_as_it_is(self) -> None:
        self.kept.parent.mkdir(parents=True)
        _ = write_executable(self.kept, self.impostor)

        result = self.run_installer()

        said = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, said)
        self.assertIn(f"SHA-256 of {self.kept} is ", result.stderr)
        self.assertIn(f"expected {self.sha256}", result.stderr)
        self.assertEqual(self.kept.read_text(encoding="utf-8"), self.impostor)
        self.assertEqual(self.kept.stat().st_mode & 0o777, 0o755)
        self.assertFalse(os.path.lexists(self.link), said)
        self.assertEqual(self.curl_calls_made(), [], "the installer downloaded again over a kept file")

    def test_a_download_of_other_bytes_is_refused_and_nothing_is_kept(self) -> None:
        result = self.run_installer()

        said = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, said)
        self.assertEqual(len(self.curl_calls_made()), 1, said)
        self.assertIn(f"expected {self.sha256}", result.stderr)
        self.assertFalse(os.path.lexists(self.kept), said)
        if self.kept.parent.exists():
            self.assertEqual(sorted(path.name for path in self.kept.parent.iterdir()), [], "a temporary file stayed")
        self.assertFalse(os.path.lexists(self.link), said)


if __name__ == "__main__":
    _ = unittest.main()
