#!/usr/bin/env python3
"""No dotfiles script names the oh-my-pi tool without a version.

When the Linux and macOS releases differ, mise.toml pins omp with one row per OS: a Mac must not install the Linux row's
darwin-arm64 build. mise 2026.10.11 applies a row's `os` filter to a bare `mise install`, but `mise install
github:sjawhar/oh-my-pi` installs every row (measured on Linux on 2027-01-01), so a script outside CI names an exact
version (`github:sjawhar/oh-my-pi@<version>`) or names no tool. When both take one release, mise.toml has one entry:
mise 2026.10.11 refuses two rows of one version ("multiple requests share the same install destination", measured
2027-01-02). CI (.github/), tests, documents and mise.toml itself may name the bare key.
"""

from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
KEY = "github:sjawhar/oh-my-pi"
BARE = re.compile(re.escape(KEY) + r"(?!@)")
EXEMPT = re.compile(r"^(?:\.github/|docs/|mise\.toml$)|(?:^|/)(?:tests|__tests__)/|\.md$")


def offenders(files: dict[str, str]) -> list[str]:
    return [f"{path}:{text.count(chr(10), 0, m.start()) + 1}" for path, text in sorted(files.items())
            if not EXEMPT.search(path) for m in BARE.finditer(text)]


def mentions(files: dict[str, str]) -> int:
    return sum(text.count(KEY) for path, text in files.items() if not EXEMPT.search(path))


def tracked() -> dict[str, str]:
    names = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z"], capture_output=True, check=True).stdout
    files = {}
    for name in names.decode().split("\0"):
        path = REPO / name
        if name and path.is_file() and not path.is_symlink():
            try:
                files[name] = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
    return files


class NamedInstall(unittest.TestCase):
    def test_the_checker_flags_the_bare_key_and_passes_a_version(self) -> None:
        files = {
            "installers/x.sh": f'mise install "{KEY}"\n"$MISE" exec {KEY} -- omp\n',
            "installers/y.sh": f'mise install "{KEY}@18.18.6-sami.1"\n',
            ".github/workflows/z.yml": f"tools: {KEY}\n",
            "scripts/tests/test_z.py": f'"{KEY}"\n',
        }
        self.assertEqual(offenders(files), ["installers/x.sh:1", "installers/x.sh:2"])
        self.assertEqual(mentions(files), 3)

    def test_every_script_outside_ci_names_a_version(self) -> None:
        files = tracked()
        self.assertGreater(len(files), 100, "git ls-files listed too few files to say anything")
        self.assertGreaterEqual(mentions(files), 2, f"no script names {KEY}, so the scan saw nothing: UNKNOWN")
        self.assertEqual(offenders(files), [])


if __name__ == "__main__":
    unittest.main()
