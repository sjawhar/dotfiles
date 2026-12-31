#!/usr/bin/env python3
"""installers/mise.sh writes ~/.miserc.toml so that mise ends its config search below this home.

A test that runs a command with HOME set to a temporary directory and the caller's PATH reaches a
mise shim. With the working directory under the real home, mise looked for project config in each
parent directory, found ~/.config/mise/config.toml, loaded it as a project config that is not
trusted under that HOME, and exited 1. On 2026-12-31 that failed 78 agent-infra Go test cases in
legion/dbsnapshot and TestTheLeanKitSetupCommand in a worktree under /home/sami, which passed in a
tree under /mnt/scratch. A ceiling at the home stops the search below it, and mise reads
~/.miserc.toml from any directory under the home when the caller's HOME is outside the home.

Technique: DOTFILES_DIR points the installer at a scratch dotfiles tree whose bin/mise is a stand-in
that does nothing, and HOME at a scratch home. The real mise then loads config under two HOMEs:
the scratch home (the owner), and another directory (a test's HOME).

MiseDownloadIsChecked, below, tests the installer's download of mise itself; its docstring says how.
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

from scripts.tests.test_dotfiles_sync import real_binary

INSTALLER = Path(__file__).resolve().parents[2] / "installers/mise.sh"
MARKER = "# Written by installers/mise.sh in the dotfiles. Delete this line to keep your own edits."


class MiseInstallerCeiling(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.other = self.root / "other-home"
        self.work = self.home / "src" / "project"
        for d in (self.home, self.other, self.work):
            d.mkdir(parents=True)
        self.dotfiles = self.root / "dotfiles"
        (self.dotfiles / "bin").mkdir(parents=True)
        (self.dotfiles / "mise").mkdir()
        # [env] makes mise require trust before it loads the file as a project config.
        (self.dotfiles / "mise.toml").write_text('[env]\nFROM_GLOBAL = "1"\n')
        (self.dotfiles / "mise" / "mise.conf").write_text("")
        stand_in = self.dotfiles / "bin" / "mise"
        stand_in.write_text("#!/bin/sh\nexit 0\n")
        stand_in.chmod(0o755)
        self.miserc = self.home / ".miserc.toml"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def install(self, home: Path | None = None) -> subprocess.CompletedProcess[str]:
        env = {"HOME": str(home or self.home), "PATH": "/usr/bin:/bin", "DOTFILES_DIR": str(self.dotfiles)}
        r = subprocess.run(["bash", str(INSTALLER), "--skip-mise"], capture_output=True, text=True, env=env,
                           cwd=self.root, check=False, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def mise_env(self, home: Path) -> subprocess.CompletedProcess[str]:
        mise = real_binary("mise")
        return subprocess.run([mise, "env"], capture_output=True, text=True, cwd=self.work,
                              env={"HOME": str(home), "PATH": "/usr/bin:/bin"}, check=False, timeout=60)

    def test_writes_a_ceiling_at_the_home(self) -> None:
        self.install()
        self.assertEqual(self.miserc.read_text(), f"{MARKER}\nceiling_paths = ['{self.home}']\n")

    def test_a_second_run_changes_nothing(self) -> None:
        self.install()
        before = self.miserc.stat()
        r = self.install()
        after = self.miserc.stat()
        self.assertEqual((before.st_ino, before.st_mtime_ns), (after.st_ino, after.st_mtime_ns))
        self.assertNotIn("wrote", r.stdout)

    def test_rewrites_its_own_file_and_leaves_another(self) -> None:
        self.miserc.write_text(f"{MARKER}\nceiling_paths = ['/elsewhere']\n")
        self.install()
        self.assertEqual(self.miserc.read_text(), f"{MARKER}\nceiling_paths = ['{self.home}']\n")
        own = "env = ['development']\n"
        self.miserc.write_text(own)
        r = self.install()
        self.assertEqual(self.miserc.read_text(), own)
        self.assertIn(f"{self.miserc} was not written here", r.stderr)

    def test_a_foreign_home_under_this_home_no_longer_reads_the_global_config(self) -> None:
        self.install()
        self.miserc.rename(self.root / "kept.toml")
        # Control: without the ceiling, the failure this installer step exists for.
        r = self.mise_env(self.other)
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("are not trusted", r.stderr)
        (self.root / "kept.toml").rename(self.miserc)
        r = self.mise_env(self.other)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("FROM_GLOBAL", r.stdout)
        # The owner still loads the file as the global config.
        r = self.mise_env(self.home)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("FROM_GLOBAL=1", r.stdout)

    def test_a_home_reached_through_a_symlink_gets_its_real_path(self) -> None:
        # mise compares the ceiling with the working directory's real path; a ceiling at the
        # link's path does not stop the search.
        link = self.root / "link-home"
        link.symlink_to(self.home)
        self.install(link)
        self.assertEqual(self.miserc.read_text(), f"{MARKER}\nceiling_paths = ['{self.home}']\n")
        r = self.mise_env(self.other)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("FROM_GLOBAL", r.stdout)


RELEASE = "https://github.com/jdx/mise/releases/download"
SYSTEM_PATH = "/usr/bin:/bin"
# (uname -s, uname -m): the release's name for the platform, and the installer's variable for its sum.
PLATFORMS = {
    ("Linux", "x86_64"): ("linux-x64", "MISE_SHA256_LINUX_X64"),
    ("Linux", "aarch64"): ("linux-arm64", "MISE_SHA256_LINUX_ARM64"),
    ("Darwin", "x86_64"): ("macos-x64", "MISE_SHA256_MACOS_X64"),
    ("Darwin", "arm64"): ("macos-arm64", "MISE_SHA256_MACOS_ARM64"),
}
FAKE_MISE = b"#!/bin/sh\n# the mise in the test's archive\nexit 0\n"
STUB_CURL = r"""#!/bin/bash
# Serves $FAKE_WEB/<host>/<path> for a URL, to the -o file or stdout, and logs the URL. Exits 22,
# as curl -f does for an HTTP error, when the web holds no such file.
url="" out="" prev=""
for arg in "$@"; do
    case $arg in http://* | https://*) url=$arg ;; esac
    [[ $prev != -o ]] || out=$arg
    prev=$arg
done
printf '%s\n' "$url" >>"$CURL_LOG"
file="$FAKE_WEB/${url#*://}"
[[ -f $file ]] || exit 22
if [[ -n $out ]]; then cp "$file" "$out"; else cat "$file"; fi
"""
STUB_UNAME = """#!/bin/sh
case "$1" in
    -s) echo "$FAKE_UNAME_S" ;;
    -m) echo "$FAKE_UNAME_M" ;;
    *) exec /usr/bin/uname "$@" ;;
esac
"""
# What https://mise.run would do if it served the wrong bytes: install them.
TAMPERED_MISE_RUN = """#!/bin/sh
mkdir -p "$(dirname "$MISE_INSTALL_PATH")"
cp "$FAKE_WEB/tampered-mise" "$MISE_INSTALL_PATH"
chmod 755 "$MISE_INSTALL_PATH"
"""


def archive(mise: bytes) -> bytes:
    """A .tar.gz laid out as mise's release archives are: mise/bin/mise and more."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data, mode in (("mise/LICENSE", b"MIT\n", 0o644), ("mise/bin/mise", mise, 0o755)):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


ARCHIVE = archive(FAKE_MISE)
ARCHIVE_SUM = hashlib.sha256(ARCHIVE).hexdigest()


class MiseDownloadIsChecked(unittest.TestCase):
    """installers/mise.sh downloads mise's release archive for this OS and architecture from GitHub,
    and installs it only when its SHA-256 is the one pinned beside MISE_VERSION.

    Before, it piped https://mise.run to sh: whatever that URL served ran, and chose the binary.

    Technique, with no network: a stub curl first on PATH serves files from a scratch web directory
    and logs each URL it is asked for, and a stub uname reports the OS and architecture under test.
    Each case runs a copy of installers/mise.sh and lib.sh in a scratch dotfiles tree that has no
    bin/mise, so ensure_command runs the download. A tampered web serves an archive that is not the
    pinned one at every URL an installer could ask for, mise.run included (as a script that installs
    it), so a case fails for any installer that installs bytes it did not check.
    """

    def setUp(self) -> None:
        self.assertIsNone(shutil.which("mise", path=SYSTEM_PATH),
                          f"a mise in {SYSTEM_PATH} makes ensure_command skip the download these cases test")

    def tree(self) -> Path:
        """A fresh scratch dotfiles tree, home, stubs, web and TMPDIR under one directory."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        t = Path(tmp.name).resolve()
        installers = t / "dotfiles" / "installers"
        installers.mkdir(parents=True)
        for name in ("mise.sh", "lib.sh"):
            shutil.copy2(INSTALLER.parent / name, installers / name)
        (t / "dotfiles" / "mise").mkdir()
        (t / "dotfiles" / "mise.toml").write_text("")
        (t / "dotfiles" / "mise" / "mise.conf").write_text("")
        for d in ("home", "web", "stub", "tmp"):
            (t / d).mkdir()
        for name, text in (("curl", STUB_CURL), ("uname", STUB_UNAME)):
            (t / "stub" / name).write_text(text)
            (t / "stub" / name).chmod(0o755)
        return t

    def version(self, t: Path) -> str:
        m = re.search(r"^MISE_VERSION=(v\S+)$", (t / "dotfiles/installers/mise.sh").read_text(), re.M)
        assert m, "installers/mise.sh has no MISE_VERSION= line"
        return m.group(1)

    def url(self, t: Path, platform: str) -> str:
        v = self.version(t)
        return f"{RELEASE}/{v}/mise-{v}-{platform}.tar.gz"

    def serve(self, t: Path, url: str, data: bytes) -> None:
        path = t / "web" / url.split("://", 1)[1]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def serve_tampered(self, t: Path) -> None:
        for platform, _ in PLATFORMS.values():
            self.serve(t, self.url(t, platform), ARCHIVE)
        self.serve(t, "https://mise.run", TAMPERED_MISE_RUN.encode())
        (t / "web" / "tampered-mise").write_bytes(FAKE_MISE)

    def run_installer(self, t: Path, uname_s: str, uname_m: str) -> subprocess.CompletedProcess[str]:
        env = {"HOME": str(t / "home"), "PATH": f"{t / 'stub'}:{SYSTEM_PATH}",
               "DOTFILES_DIR": str(t / "dotfiles"), "TMPDIR": str(t / "tmp"), "FAKE_WEB": str(t / "web"),
               "CURL_LOG": str(t / "curl.log"), "FAKE_UNAME_S": uname_s, "FAKE_UNAME_M": uname_m}
        return subprocess.run(["bash", str(t / "dotfiles/installers/mise.sh"), "--skip-mise"],
                              capture_output=True, text=True, env=env, cwd=t, check=False, timeout=60)

    def requests(self, t: Path) -> list[str]:
        log = t / "curl.log"
        return log.read_text().splitlines() if log.exists() else []

    def assert_installed_nothing(self, t: Path, r: subprocess.CompletedProcess[str]) -> None:
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("installed nothing", r.stderr)
        bin_dir = t / "dotfiles" / "bin"
        self.assertEqual(sorted(p.name for p in bin_dir.iterdir()) if bin_dir.exists() else [], [])
        self.assertEqual(list((t / "tmp").iterdir()), [], "the download is left in TMPDIR")

    def test_installs_the_archive_whose_sum_is_pinned(self) -> None:
        for (uname_s, uname_m), (platform, var) in PLATFORMS.items():
            with self.subTest(platform=platform):
                t = self.tree()
                installer = t / "dotfiles/installers/mise.sh"
                text, n = re.subn(rf"^{var}=[0-9a-f]{{64}}$", f"{var}={ARCHIVE_SUM}",
                                  installer.read_text(), flags=re.M)
                self.assertEqual(n, 1, f"installers/mise.sh pins no {var}=<sha256>")
                installer.write_text(text)
                url = self.url(t, platform)
                self.serve(t, url, ARCHIVE)
                r = self.run_installer(t, uname_s, uname_m)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                mise = t / "dotfiles" / "bin" / "mise"
                self.assertEqual(mise.read_bytes(), FAKE_MISE)
                self.assertTrue(os.access(mise, os.X_OK))
                self.assertEqual(self.requests(t), [url])
                self.assertEqual(sorted(p.name for p in mise.parent.iterdir()), ["mise"])
                self.assertEqual(list((t / "tmp").iterdir()), [], "the download is left in TMPDIR")

    def test_a_wrong_sum_installs_nothing(self) -> None:
        for (uname_s, uname_m), (platform, var) in PLATFORMS.items():
            with self.subTest(platform=platform):
                t = self.tree()
                self.serve_tampered(t)
                r = self.run_installer(t, uname_s, uname_m)
                self.assert_installed_nothing(t, r)
                m = re.search(rf"^{var}=([0-9a-f]{{64}})$", (t / "dotfiles/installers/mise.sh").read_text(), re.M)
                assert m, f"installers/mise.sh pins no {var}=<sha256>"
                self.assertIn(f"is {ARCHIVE_SUM}, expected {m.group(1)}", r.stderr)
                self.assertEqual(self.requests(t), [self.url(t, platform)])

    def test_an_unknown_platform_downloads_nothing(self) -> None:
        for uname_s, uname_m, named in (("Linux", "riscv64", "riscv64"), ("Linux", "armv7l", "armv7l"),
                                        ("FreeBSD", "amd64", "FreeBSD")):
            with self.subTest(uname_s=uname_s, uname_m=uname_m):
                t = self.tree()
                self.serve_tampered(t)
                r = self.run_installer(t, uname_s, uname_m)
                self.assert_installed_nothing(t, r)
                self.assertIn(named, r.stderr)
                self.assertEqual(self.requests(t), [])

    def test_a_failed_download_installs_nothing(self) -> None:
        t = self.tree()
        r = self.run_installer(t, "Linux", "x86_64")
        self.assert_installed_nothing(t, r)
        self.assertIn(f"could not download {self.url(t, 'linux-x64')}", r.stderr)


if __name__ == "__main__":
    unittest.main()
