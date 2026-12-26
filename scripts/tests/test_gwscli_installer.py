#!/usr/bin/env python3
"""Regression tests for installers/gwscli.sh, which keeps gwscli's Linux x86_64 binary at its pinned version and SHA-256
and links it as bin/gwscli.

Google's download URL names no version, so a download can be another binary than the pinned one. The installer keeps a
binary only when its SHA-256 is the pinned one and its `version` exits 0 and prints the pinned version, links bin/gwscli
to the kept file, and never downloads over it again. The rows hold each part: a refusal of other bytes, kept or
downloaded; a refusal of a binary that prints another version, kept or downloaded, which says the two pins name
different binaries; a refusal of a download whose `version` exits non-zero, which does not say so, since that binary
may be the pinned one unable to run; an install that keeps the download and links it; a version check that leaves
nothing in the caller's directories; and a second run that changes nothing (installers/AGENTS.md). The real binary's
glog writes its log to GOOGLE_LOG_DIR, else TEST_TMPDIR, else TMPDIR.

Each test runs a copy of the installer and lib.sh in a miniature dotfiles directory, with a HOME and a TMPDIR of the
test's own and a stand-in curl first on PATH, so no test reaches the network. Each binary offered, downloaded or kept,
is a script that prints a version. The refusals of other bytes offer one that prints the pinned version, so only the
SHA-256 check stands between it and bin/gwscli. The other rows pin the copy's SHA256_LINUX_X86_64 to the offered
script's own SHA-256, so the checks after the SHA-256 one decide what happens to it. Every row ends with nothing in the
test's TMPDIR.
"""

from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import stat
import subprocess
import unittest
from pathlib import Path
from typing import override

from shims.tests.bounded_launch import ROOT, BoundedTestCase, write_executable

INSTALLER = ROOT / "installers" / "gwscli.sh"
LIB = ROOT / "installers" / "lib.sh"
# Only Linux x86_64 has a pinned gwscli; elsewhere the installer installs nothing.
PINNED_PLATFORM = platform.system() == "Linux" and platform.machine() == "x86_64"
# A version no pin will name, for a binary that passes the SHA-256 check and prints the wrong version.
ANOTHER_VERSION = "0.0.0"
# What a refusal says only when the binary ran and printed another version: then the two pins name different binaries.
PIN_ADVICE = "change them together"
# A curl that records its arguments and writes $DOWNLOAD to its -o file.
CURL_STUB = r"""#!/bin/bash
printf '%s\n' "$*" >> "$CURL_CALLS"
while (( $# )); do
  if [[ "$1" == -o ]]; then printf '%s' "$DOWNLOAD" > "$2"; shift; fi
  shift
done
"""


def installer_value(name: str, pattern: str) -> str:
    """The value installers/gwscli.sh gives NAME, so these tests do not pin it a second time."""
    found = re.search(rf"^{name}=({pattern})$", INSTALLER.read_text(encoding="utf-8"), re.MULTILINE)
    if found is None:
        raise AssertionError(f"{INSTALLER} sets no {name}")
    return found.group(1)


def version_script(version: str) -> str:
    """A stand-in gwscli binary: a script that prints `gwscli version VERSION`, as the real one's `version` does."""
    return f"#!/bin/sh\necho 'gwscli version {version}'\n"


def tmpdir_writer_script(version: str) -> str:
    """A stand-in gwscli binary that writes a log in glog's directory, records it and TEST_TMPDIR, and prints
    `gwscli version VERSION`; a write that fails fails its `version`."""
    return (
        "#!/bin/sh\n"
        """log_dir="${GOOGLE_LOG_DIR:-${TEST_TMPDIR:-$TMPDIR}}"\n"""
        """printf '%s\\n' "$log_dir" >> "$VERSION_TMPDIRS"\n"""
        """printf '%s\\n' "$TEST_TMPDIR" >> "${VERSION_TMPDIRS}.test-tmpdir"\n"""
        """touch "$log_dir/gwscli.stub.log.INFO.x" || exit 1\n"""
        f"echo 'gwscli version {version}'\n"
    )


@unittest.skipUnless(PINNED_PLATFORM, "installers/gwscli.sh pins a binary for Linux x86_64 alone")
class GwscliInstaller(BoundedTestCase):
    version: str = ""
    sha256: str = ""
    url: str = ""
    dotfiles: Path = Path()
    installer: Path = Path()
    kept: Path = Path()
    link: Path = Path()
    curl_calls: Path = Path()
    binary: str = ""
    env: dict[str, str] = {}

    @override
    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        self.version = installer_value("VERSION", r"[0-9.]+")
        self.sha256 = installer_value("SHA256_LINUX_X86_64", r"[0-9a-f]{64}")
        self.url = installer_value("URL_LINUX_X86_64", r"https://\S+")
        self.dotfiles = self.root / "dotfiles"
        (self.dotfiles / "installers").mkdir(parents=True)
        for source in (INSTALLER, LIB):
            _ = shutil.copy2(source, self.dotfiles / "installers" / source.name)
        self.installer = self.dotfiles / "installers" / INSTALLER.name
        self.kept = self.home / ".local/share/gwscli" / self.version / "gwscli"
        self.link = self.dotfiles / "bin" / "gwscli"
        # It prints the pinned version, so it passes every check but the SHA-256 one until a test pins its SHA-256.
        self.binary = version_script(self.version)
        self.curl_calls = self.root / "curl-calls"
        stubs = self.root / "stubs"
        _ = write_executable(stubs / "curl", CURL_STUB)
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{stubs}:/usr/bin:/bin",
            "DOTFILES_DIR": str(self.dotfiles),
            "TMPDIR": str(self.tmpdir),
            "CURL_CALLS": str(self.curl_calls),
            "DOWNLOAD": self.binary,
        }

    def serve(self, binary: str) -> None:
        """The stand-in curl serves BINARY, and the installer's copy pins BINARY's SHA-256, so BINARY passes the SHA-256
        check."""
        self.env["DOWNLOAD"] = binary
        digest = hashlib.sha256(binary.encode()).hexdigest()
        text, count = re.subn(
            rf"^SHA256_LINUX_X86_64={self.sha256}$",
            f"SHA256_LINUX_X86_64={digest}",
            self.installer.read_text(encoding="utf-8"),
            flags=re.MULTILINE,
        )
        self.assertEqual(count, 1, f"{self.installer} sets SHA256_LINUX_X86_64={self.sha256} not exactly once")
        _ = self.installer.write_text(text, encoding="utf-8")

    def run_installer(self) -> subprocess.CompletedProcess[str]:
        result: subprocess.CompletedProcess[str] = self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
            ["bash", "installers/gwscli.sh"], cwd=self.dotfiles, env=self.env
        )
        return result

    def curl_calls_made(self) -> list[str]:
        return self.curl_calls.read_text(encoding="utf-8").splitlines() if self.curl_calls.exists() else []

    def tmpdir_entries(self) -> list[str]:
        """What the installer left in the TMPDIR it was given: each `version` runs with a private one made there, which
        the installer removes on every exit."""
        return sorted(path.name for path in self.tmpdir.iterdir())

    def installed(self) -> tuple[bytes, int, int, int, str, int]:
        """What an install leaves: the kept file's bytes, mode, mtime and inode, and the link's target and inode."""
        kept, link = os.lstat(self.kept), os.lstat(self.link)
        return (
            self.kept.read_bytes(),
            stat.S_IMODE(kept.st_mode),
            kept.st_mtime_ns,
            kept.st_ino,
            os.readlink(self.link),
            link.st_ino,
        )

    def test_a_kept_file_of_other_bytes_is_refused_and_left_as_it_is(self) -> None:
        self.kept.parent.mkdir(parents=True)
        _ = write_executable(self.kept, self.binary)

        result = self.run_installer()

        said = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, said)
        self.assertIn(f"SHA-256 of {self.kept} is ", result.stderr)
        self.assertIn(f"expected {self.sha256}", result.stderr)
        self.assertEqual(self.kept.read_text(encoding="utf-8"), self.binary)
        self.assertEqual(self.kept.stat().st_mode & 0o777, 0o755)
        self.assertFalse(os.path.lexists(self.link), said)
        self.assertEqual(self.curl_calls_made(), [], "the installer downloaded again over a kept file")
        self.assertEqual(self.tmpdir_entries(), [], said)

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
        self.assertEqual(self.tmpdir_entries(), [], said)

    def test_a_download_that_prints_the_pinned_version_is_kept_and_linked(self) -> None:
        self.serve(self.binary)

        result = self.run_installer()

        said = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, said)
        self.assertEqual(len(self.curl_calls_made()), 1, said)
        self.assertTrue(self.kept.is_file() and not self.kept.is_symlink(), f"{self.kept} is not a file: {said}")
        self.assertEqual(stat.S_IMODE(self.kept.stat().st_mode), 0o755)
        self.assertEqual(self.kept.read_bytes(), self.binary.encode())
        self.assertEqual(sorted(path.name for path in self.kept.parent.iterdir()), ["gwscli"], "a temporary file stayed")
        self.assertTrue(self.link.is_symlink(), f"{self.link} is not a link: {said}")
        self.assertEqual(os.readlink(self.link), str(self.kept))
        self.assertEqual(self.tmpdir_entries(), [], said)

    def test_the_version_check_leaves_nothing_in_the_callers_tmpdir(self) -> None:
        tmpdirs = self.root / "version-tmpdirs"
        self.env["VERSION_TMPDIRS"] = str(tmpdirs)
        self.serve(tmpdir_writer_script(self.version))

        result = self.run_installer()

        said = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, said)
        self.assertEqual(self.tmpdir_entries(), [], said)
        self.assertTrue(tmpdirs.exists(), f"the installer did not run the download's `version`: {said}")
        given = tmpdirs.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(given), 1, given)
        self.assertEqual(Path(given[0]).parent, self.tmpdir, f"`version` ran with TMPDIR={given[0]}, not one in ours")
        self.assertFalse(os.path.lexists(given[0]), f"`version`'s TMPDIR {given[0]} stayed")

    def test_the_version_check_ignores_callers_log_directories(self) -> None:
        self.serve(tmpdir_writer_script(self.version))
        for variable in ("GOOGLE_LOG_DIR", "TEST_TMPDIR"):
            with self.subTest(variable=variable):
                _ = self.env.pop("GOOGLE_LOG_DIR", None)
                tmpdirs = self.root / f"version-log-dirs-{variable}"
                self.env["VERSION_TMPDIRS"] = str(tmpdirs)
                caller_log_dir = self.root / variable
                caller_log_dir.mkdir()
                self.env[variable] = str(caller_log_dir)

                result = self.run_installer()

                said = result.stdout + result.stderr
                self.assertEqual(result.returncode, 0, said)
                self.assertEqual(list(caller_log_dir.iterdir()), [], said)
                self.assertEqual(self.tmpdir_entries(), [], said)
                given = tmpdirs.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(given), 1, given)
                recorded = Path(given[-1])
                self.assertEqual(recorded.parent, self.tmpdir, f"`version` used log directory {recorded}")
                test_tmpdirs = Path(f"{tmpdirs}.test-tmpdir").read_text(encoding="utf-8").splitlines()
                self.assertEqual(test_tmpdirs, [str(recorded)], f"`version` inherited TEST_TMPDIR: {said}")
                self.assertFalse(os.path.lexists(recorded), f"`version`'s log directory {recorded} stayed")

    def test_a_second_run_downloads_nothing_and_changes_nothing(self) -> None:
        tmpdirs = self.root / "version-tmpdirs"
        self.env["VERSION_TMPDIRS"] = str(tmpdirs)
        self.serve(tmpdir_writer_script(self.version))
        first = self.run_installer()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        before = self.installed()
        self.curl_calls.unlink()

        result = self.run_installer()

        said = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, said)
        self.assertEqual(self.curl_calls_made(), [], "the installer downloaded again over a kept file")
        self.assertEqual(self.installed(), before, said)
        given = tmpdirs.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(given), 2, given)
        self.assertEqual(Path(given[1]).parent, self.tmpdir, f"kept `version` used log directory {given[1]}")
        self.assertFalse(os.path.lexists(given[1]), f"kept `version`'s log directory {given[1]} stayed")
        self.assertEqual(self.tmpdir_entries(), [], said)

    def test_a_download_that_prints_another_version_is_refused_and_nothing_is_kept(self) -> None:
        self.serve(version_script(ANOTHER_VERSION))

        result = self.run_installer()

        said = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, said)
        self.assertEqual(len(self.curl_calls_made()), 1, said)
        self.assertFalse(os.path.lexists(self.kept), f"a download refused for its version was kept: {said}")
        if self.kept.parent.exists():
            self.assertEqual(sorted(path.name for path in self.kept.parent.iterdir()), [], "a temporary file stayed")
        self.assertIn(
            f"`version` of the download from {self.url} exited 0 and printed 'gwscli version {ANOTHER_VERSION}'",
            result.stderr,
        )
        self.assertIn(f"'gwscli version {self.version}'", result.stderr)
        self.assertIn("kept nothing", result.stderr)
        self.assertIn(PIN_ADVICE, result.stderr)
        self.assertNotIn(".gwscli.", result.stderr, "the refusal names the temporary file, which it removed")
        self.assertFalse(os.path.lexists(self.link), said)
        self.assertEqual(self.tmpdir_entries(), [], said)

    def test_a_download_whose_version_exits_non_zero_is_refused_without_the_pin_advice(self) -> None:
        # It prints the pinned version, so only its exit status refuses it: it may be the pinned binary, unable to run.
        self.serve(version_script(self.version) + "exit 3\n")

        result = self.run_installer()

        said = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, said)
        self.assertEqual(len(self.curl_calls_made()), 1, said)
        self.assertIn(f"`version` of the download from {self.url} exited 3", result.stderr)
        self.assertIn("kept nothing", result.stderr)
        self.assertNotIn(PIN_ADVICE, result.stderr)
        self.assertFalse(os.path.lexists(self.kept), f"a download refused for its exit status was kept: {said}")
        if self.kept.parent.exists():
            self.assertEqual(sorted(path.name for path in self.kept.parent.iterdir()), [], "a temporary file stayed")
        self.assertFalse(os.path.lexists(self.link), said)
        self.assertEqual(self.tmpdir_entries(), [], said)

    def test_a_kept_file_that_prints_another_version_is_refused_and_left_as_it_is(self) -> None:
        binary = version_script(ANOTHER_VERSION)
        self.serve(binary)
        self.kept.parent.mkdir(parents=True)
        _ = write_executable(self.kept, binary)
        kept = os.lstat(self.kept)
        before = (self.kept.read_bytes(), stat.S_IMODE(kept.st_mode), kept.st_mtime_ns, kept.st_ino)

        result = self.run_installer()

        said = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, said)
        self.assertIn(
            f"`version` of {self.kept} exited 0 and printed 'gwscli version {ANOTHER_VERSION}'", result.stderr
        )
        self.assertIn(f"'gwscli version {self.version}'", result.stderr)
        self.assertIn("changed nothing", result.stderr)
        self.assertIn(PIN_ADVICE, result.stderr)
        kept = os.lstat(self.kept)
        self.assertEqual((self.kept.read_bytes(), stat.S_IMODE(kept.st_mode), kept.st_mtime_ns, kept.st_ino), before)
        self.assertEqual(self.curl_calls_made(), [], "the installer downloaded again over a kept file")
        self.assertFalse(os.path.lexists(self.link), said)
        self.assertEqual(self.tmpdir_entries(), [], said)


if __name__ == "__main__":
    _ = unittest.main()
