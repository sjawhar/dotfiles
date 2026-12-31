#!/usr/bin/env python3
"""Which gh calls start scripts/gh-expand-aliases, the Python helper shims/gh runs to expand the aliases a gh config
holds. It took 0.84 to 1.13 s in each of 7 traced gh calls on a busy pod (sami-devpods, 2026-12-31), and every agent
call paid it for a config that holds only `version: "1"`.

The helper here is a stub, in a copy of this checkout, that records each start and hands back the words it was given.
Each case has a control the same stub must record, so a pass means the shim skipped the helper and not that the stub
never ran. test_gh_alias_expansion.py runs the real helper on each spelling of the key."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import override

from bounded_launch import ROOT, BoundedTestCase, write_executable

HELPER = r"""#!/bin/bash
printf 'start\n' >> "$STARTS"
printf '%s\0' "$@"
"""


def mirror_with_a_recording_helper(destination: Path) -> Path:
    """A checkout holding every file of this one by name, with scripts/gh-expand-aliases replaced by HELPER. shims/gh is
    a copy, since it resolves a symbolic link of its own path back to the checkout it was copied from."""
    destination.mkdir(parents=True)
    for entry in ROOT.iterdir():
        if entry.name not in ("scripts", "shims"):
            (destination / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
            continue
        (destination / entry.name).mkdir()
        for member in (ROOT / entry.name).iterdir():
            target = destination / entry.name / member.name
            if entry.name == "scripts" and member.name == "gh-expand-aliases":
                _ = write_executable(target, HELPER)
            elif entry.name == "shims" and member.name == "gh":
                _ = shutil.copyfile(member, target)
                target.chmod(0o755)
            else:
                target.symlink_to(member, target_is_directory=member.is_dir())
    return destination


class GhAliasHelperStarts(BoundedTestCase):
    env: dict[str, str]  # pyright: ignore[reportUninitializedInstanceVariable]
    calls: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    starts: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    shim: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    config: Path  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        self.calls = self.root / "calls"
        self.starts = self.root / "starts"
        self.config = self.xdg / "gh" / "config.yml"
        self.config.parent.mkdir(parents=True)
        checkout = mirror_with_a_recording_helper(self.root / "checkout")
        self.shim = checkout / "shims" / "gh"
        fake_gh = write_executable(self.root / "bin" / "gh",
                                   '#!/bin/bash\nprintf "%s\\0" "$@" >> "$CALLS"\nexit 0\n')
        self.env = {
            "PATH": os.pathsep.join([str(fake_gh.parent), os.defpath]),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "CALLS": str(self.calls),
            "STARTS": str(self.starts),
            "DOTFILES_DIR": str(checkout),
            "GIT_CONFIG_NOSYSTEM": "1",
            "KNIVES_GH_BYPASS": "1",
        }

    def gh(self, *args: str) -> subprocess.CompletedProcess[str]:
        self.calls.unlink(missing_ok=True)
        self.starts.unlink(missing_ok=True)
        return self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            [str(self.shim), *args], cwd=self.root, env=self.env, text=True)

    def started(self) -> int:
        return len(self.starts.read_text(encoding="utf-8").splitlines()) if self.starts.exists() else 0

    def sent(self) -> list[bytes]:
        return self.calls.read_bytes().split(b"\0")[:-1]

    def test_a_config_that_cannot_hold_an_alias_starts_no_helper(self) -> None:
        for name, text, expands in (
            ("the agent config's one line", b'version: "1"\n', False),
            ("other settings", b"git_protocol: https\nprompt: disabled\n", False),
            ("an empty file", b"", False),
            ("an aliases key", b'version: "1"\naliases:\n    co: pr checkout\n', True),
            ("a JSON aliases key", b'{"aliases": {"co": "pr checkout"}}\n', True),
            ("a key spelled with an escape", b'"\\x61liases": {co: pr checkout}\n', True),
            ("a NUL at the end", b'version: "1"\n\x00', True),
            ("a NUL alone", b"\x00", True),
            ("a NUL before the text", b'\x00version: "1"\n', True),
            ("UTF-16", '\ufeffaliases:\n    co: pr checkout\n'.encode("utf-16-le"), True),
        ):
            with self.subTest(config=name):
                _ = self.config.write_bytes(text)
                result = self.gh("repo", "view", "o/r")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.started(), 1 if expands else 0)
                self.assertEqual(self.sent(), [b"repo", b"view", b"o/r"])

    def test_a_config_the_shim_cannot_read_goes_to_the_helper(self) -> None:
        """The helper reads it or refuses the call, as it did for every nonempty config."""
        self.config.unlink(missing_ok=True)
        result = self.gh("repo", "view", "o/r")
        self.assertEqual((result.returncode, self.started()), (0, 0), result.stderr)
        self.config.mkdir()
        result = self.gh("repo", "view", "o/r")
        self.assertEqual((result.returncode, self.started()), (0, 1), result.stderr)
        self.config.rmdir()
        _ = self.config.write_bytes(b'version: "1"\n')
        self.config.chmod(0)
        if os.access(self.config, os.R_OK):
            self.skipTest("this user reads a file of mode 000")
        result = self.gh("repo", "view", "o/r")
        self.assertEqual((result.returncode, self.started()), (0, 1), result.stderr)

    def test_every_kind_of_call_skips_the_helper_for_a_config_without_aliases(self) -> None:
        for argv in (["api", "repos/o/r/pulls/1", "--jq", ".title"], ["pr", "view", "1", "-R", "o/r"],
                     ["issue", "list", "-R", "o/r"], ["-R", "o/r", "pr", "view", "1"], ["repo", "view", "o/r"]):
            with self.subTest(argv=argv):
                _ = self.config.write_bytes(b'version: "1"\naliases:\n    co: pr checkout\n')
                result = self.gh(*argv)
                self.assertEqual((result.returncode, self.started()), (0, 1), result.stderr)
                _ = self.config.write_bytes(b'version: "1"\n')
                result = self.gh(*argv)
                self.assertEqual((result.returncode, self.started()), (0, 0), result.stderr)
                self.assertEqual(self.sent(), [arg.encode() for arg in argv])


if __name__ == "__main__":
    import unittest

    _ = unittest.main()
