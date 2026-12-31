#!/usr/bin/env python3
"""installers/mise.sh writes ~/.miserc.toml so that mise ends its config search below this home.

A test that runs a command with HOME set to a temporary directory and the caller's PATH reaches a
mise shim. With the working directory under the real home, mise looked for project config in each
parent directory, found ~/.config/mise/config.toml, loaded it as a project config that is not
trusted under that HOME, and exited 1. On 2026-12-31 that failed 78 Go test cases of work code in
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
from collections.abc import Callable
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
# as curl -f does for an HTTP error, when the web holds no such file. With CURL_SIGNALS_PARENT set,
# it then sends that signal to its parent.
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
[[ -z ${CURL_SIGNALS_PARENT:-} ]] || kill -s "$CURL_SIGNALS_PARENT" "$PPID"
"""
STUB_SYSTEMCTL = """#!/bin/sh
printf '%s\\n' "$*" >>"$SYSTEMCTL_LOG"
"""
STUB_FAILS_UNDER = """#!/bin/sh
case "$*" in *"$FAIL_UNDER"*) exit 1 ;; esac
exec /bin/{name} "$@"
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
    and logs each URL it is asked for, a stub uname reports the OS and architecture under test, and
    a stub systemctl logs each call. Each case runs a copy of installers/mise.sh and lib.sh in a
    scratch dotfiles tree whose bin/mise is missing or cannot run, so ensure_command runs the
    download. A tampered web serves an archive that is not the pinned one at every URL an installer
    could ask for, mise.run included (as a script that installs it), so a case fails for any
    installer that installs bytes it did not check. A refused install changes no path in the tree,
    though it can leave an empty bin/.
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
        for d in ("home", "web", "stub", "tmp", "run"):
            (t / d).mkdir()
        for name, text in (("curl", STUB_CURL), ("uname", STUB_UNAME), ("systemctl", STUB_SYSTEMCTL)):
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

    def pin(self, t: Path, platform: str, var: str) -> str:
        installer = t / "dotfiles/installers/mise.sh"
        text, n = re.subn(rf"^{var}=[0-9a-f]{{64}}$", f"{var}={ARCHIVE_SUM}", installer.read_text(), flags=re.M)
        self.assertEqual(n, 1, f"installers/mise.sh pins no {var}=<sha256>")
        installer.write_text(text)
        url = self.url(t, platform)
        self.serve(t, url, ARCHIVE)
        return url

    def run_installer(self, t: Path, uname_s: str, uname_m: str, **extra: str) -> subprocess.CompletedProcess[str]:
        env = {"HOME": str(t / "home"), "PATH": f"{t / 'stub'}:{SYSTEM_PATH}",
               "DOTFILES_DIR": str(t / "dotfiles"), "TMPDIR": str(t / "tmp"), "FAKE_WEB": str(t / "web"),
               "CURL_LOG": str(t / "curl.log"), "FAKE_UNAME_S": uname_s, "FAKE_UNAME_M": uname_m,
               "XDG_RUNTIME_DIR": str(t / "run"), "SYSTEMCTL_LOG": str(t / "systemctl.log"), **extra}
        return subprocess.run(["bash", str(t / "dotfiles/installers/mise.sh"), "--skip-mise"],
                              capture_output=True, text=True, env=env, cwd=t, check=False, timeout=60)

    def requests(self, t: Path) -> list[str]:
        log = t / "curl.log"
        return log.read_text().splitlines() if log.exists() else []

    def state(self, t: Path) -> dict[str, tuple[str, str]]:
        found: dict[str, tuple[str, str]] = {}
        for top, dirs, files in os.walk(t):
            for name in dirs + files:
                p = Path(top, name)
                rel = str(p.relative_to(t))
                if rel == "curl.log":
                    continue
                if p.is_symlink():
                    found[rel] = ("link", os.readlink(p))
                elif p.is_dir():
                    found[rel] = ("directory", "")
                elif p.is_file():
                    found[rel] = (f"file {p.stat().st_mode:o}", hashlib.sha256(p.read_bytes()).hexdigest())
                else:
                    found[rel] = ("other", "")
        return found

    def refused(self, t: Path, uname_s: str, uname_m: str, **extra: str) -> subprocess.CompletedProcess[str]:
        before = self.state(t)
        r = self.run_installer(t, uname_s, uname_m, **extra)
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        after = self.state(t)
        if "dotfiles/bin" not in before and after.get("dotfiles/bin") == ("directory", ""):
            del after["dotfiles/bin"]
        changed = sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))
        self.assertEqual(changed, [], f"changed paths {changed}: {r.stdout + r.stderr}")
        self.assertIn("installed nothing", r.stderr)
        self.assertNotIn("installed mise", r.stdout)
        return r

    def test_installs_the_archive_whose_sum_is_pinned(self) -> None:
        for (uname_s, uname_m), (platform, var) in PLATFORMS.items():
            with self.subTest(platform=platform):
                t = self.tree()
                url = self.pin(t, platform, var)
                r = self.run_installer(t, uname_s, uname_m)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                mise = t / "dotfiles" / "bin" / "mise"
                self.assertEqual(mise.read_bytes(), FAKE_MISE)
                self.assertTrue(os.access(mise, os.X_OK))
                self.assertEqual(self.requests(t), [url])
                self.assertEqual(sorted(p.name for p in mise.parent.iterdir()), ["mise"])
                self.assertEqual(list((t / "tmp").iterdir()), [], "the download is left in TMPDIR")
                self.assertNotIn("installed nothing", r.stderr)

    def test_a_wrong_sum_installs_nothing(self) -> None:
        for (uname_s, uname_m), (platform, var) in PLATFORMS.items():
            with self.subTest(platform=platform):
                t = self.tree()
                self.serve_tampered(t)
                r = self.refused(t, uname_s, uname_m)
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
                r = self.refused(t, uname_s, uname_m)
                self.assertIn(named, r.stderr)
                self.assertEqual(self.requests(t), [])

    def test_a_failed_download_installs_nothing(self) -> None:
        t = self.tree()
        r = self.refused(t, "Linux", "x86_64")
        self.assertIn(f"could not download {self.url(t, 'linux-x64')}", r.stderr)

    def test_a_refusal_leaves_the_configuration_as_it_was(self) -> None:
        t = self.tree()
        self.serve_tampered(t)
        for rel in (".config/mise/config.toml", ".config/environment.d/mise.conf"):
            own = t / "own" / Path(rel).name
            own.parent.mkdir(exist_ok=True)
            own.write_text("the person's own\n")
            (t / "home" / rel).parent.mkdir(parents=True)
            (t / "home" / rel).symlink_to(own)
        (t / "home" / ".miserc.toml").write_text(f"{MARKER}\nceiling_paths = ['/elsewhere']\n")
        self.refused(t, "Linux", "x86_64")
        self.assertFalse((t / "systemctl.log").exists())

    def test_an_install_that_cannot_finish_leaves_every_path_as_it_was(self) -> None:
        def stub_fails_under_bin(name: str) -> Callable[[Path], dict[str, str]]:
            def setup(t: Path) -> dict[str, str]:
                (t / "stub" / name).write_text(STUB_FAILS_UNDER.format(name=name))
                (t / "stub" / name).chmod(0o755)
                return {"FAIL_UNDER": str(t / "dotfiles" / "bin")}
            return setup

        def bin_is_a_file(t: Path) -> dict[str, str]:
            (t / "dotfiles" / "bin").write_text("a file\n")
            return {}

        failures: dict[str, Callable[[Path], dict[str, str]]] = {
            "mkdir fails": bin_is_a_file,
            "chmod fails": stub_fails_under_bin("chmod"),
            "mv fails": stub_fails_under_bin("mv"),
            "a SIGHUP during the download": lambda t: {"CURL_SIGNALS_PARENT": "HUP"},
            "a SIGINT during the download": lambda t: {"CURL_SIGNALS_PARENT": "INT"},
            "a SIGTERM during the download": lambda t: {"CURL_SIGNALS_PARENT": "TERM"},
        }
        for name, setup in failures.items():
            with self.subTest(name):
                t = self.tree()
                self.pin(t, *PLATFORMS[("Linux", "x86_64")])
                self.refused(t, "Linux", "x86_64", **setup(t))

        def link_to_a_directory(mise: Path) -> None:
            (mise.parents[2] / "elsewhere").mkdir()
            mise.symlink_to(mise.parents[2] / "elsewhere")

        kinds: dict[str, Callable[[Path], None]] = {
            "a link to a directory": link_to_a_directory,
            "a link to nothing": lambda mise: mise.symlink_to(mise.parent / "nothing"),
            "a directory": lambda mise: mise.mkdir(),
            "a FIFO": lambda mise: os.mkfifo(mise),
        }
        for name, make in kinds.items():
            with self.subTest(f"bin/mise is {name}"):
                t = self.tree()
                self.pin(t, *PLATFORMS[("Linux", "x86_64")])
                mise = t / "dotfiles" / "bin" / "mise"
                mise.parent.mkdir()
                make(mise)
                r = self.refused(t, "Linux", "x86_64")
                self.assertIn(f"{mise} is not a regular file", r.stderr)
                self.assertEqual(self.requests(t), [])

    def test_a_mise_that_cannot_run_is_not_taken_for_an_installed_one(self) -> None:
        with self.subTest("bin/mise is not executable"):
            t = self.tree()
            url = self.pin(t, *PLATFORMS[("Linux", "x86_64")])
            mise = t / "dotfiles" / "bin" / "mise"
            mise.parent.mkdir()
            mise.write_text("#!/bin/sh\nexit 0\n")
            r = self.run_installer(t, "Linux", "x86_64")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(self.requests(t), [url])
            self.assertEqual(mise.read_bytes(), FAKE_MISE)
            self.assertTrue(os.access(mise, os.X_OK))
        with self.subTest("mise activate fails"):
            t = self.tree()
            mise = t / "dotfiles" / "bin" / "mise"
            mise.parent.mkdir()
            mise.write_text('#!/bin/sh\n[ "$1" != activate ] || { echo "mise: activate failed" >&2; exit 1; }\n')
            mise.chmod(0o755)
            r = self.run_installer(t, "Linux", "x86_64")
            self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("mise: activate failed", r.stderr)


if __name__ == "__main__":
    unittest.main()
