#!/usr/bin/env python3
"""Tests for installers/git.sh: git from ppa:git-core/ppa at the one release shims/git reads as.

The installer runs with a PATH of fakes and real tools only. Each fake (sudo, curl, apt-get,
apt-cache, dpkg-query) writes one line per call to a log; the fake sudo runs its command as the
test user, and the git at INSTALL_ROOT/usr/bin/git prints the version the fake dpkg-query has.
gpg, dpkg (only --compare-versions), mktemp, install, tee, mv, grep and awk are real. The keys are
real OpenPGP keys this test makes, and the installer copy pins the first one's fingerprint in
place of the PPA's. Every path the installer writes or reads is under INSTALL_ROOT, a temporary
directory.
"""

from __future__ import annotations

import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import ClassVar, final, override


DOTFILES = Path(__file__).resolve().parents[2]
INSTALLER = DOTFILES / "installers" / "git.sh"
LIBRARY = DOTFILES / "installers" / "lib.sh"
LINE = re.search(r"^GIT_LINE=(\S+)$", INSTALLER.read_text(encoding="utf-8"), re.MULTILINE)
assert LINE is not None, "installers/git.sh sets no GIT_LINE"
GIT_LINE = LINE.group(1)
NEXT_LINE = f"{GIT_LINE.split('.')[0]}.{int(GIT_LINE.split('.')[1]) + 1}"
VERSION = f"1:{GIT_LINE}.1-0ppa1~ubuntu24.04.1"
POINT_RELEASE = f"1:{GIT_LINE}.0-0ppa1~ubuntu24.04.2"
NEWER_VERSION = f"1:{NEXT_LINE}.0-0ppa1~ubuntu24.04.1"
UBUNTU_VERSION = "1:2.43.0-1ubuntu7.5"
INSTALL = f"apt-get install -y git={VERSION} git-man={VERSION}"
KEYSERVER = "https://keyserver.ubuntu.com/pks/lookup?op=get&options=mr&search=0x"
SOURCES_TEXT = (
    "# Written by installers/git.sh: git from ppa:git-core/ppa, signed by the key in "
    "/etc/apt/keyrings/git-core-ppa.asc.\n"
    "Types: deb\n"
    "URIs: https://ppa.launchpadcontent.net/git-core/ppa/ubuntu\n"
    "Suites: noble\n"
    "Components: main\n"
    "Signed-By: /etc/apt/keyrings/git-core-ppa.asc\n"
)
PREFERENCES_TEXT = (
    f"# Written by installers/git.sh: git from ppa:git-core/ppa at {GIT_LINE}, the release shims/git reads as.\n"
    "# To move it, change GIT_LINE in installers/git.sh and shims/git's tables together, and run it again.\n"
    "Package: src:git\n"
    f"Pin: version 1:{GIT_LINE}.*\n"
    "Pin-Priority: 990\n"
    "\n"
    "Package: src:git\n"
    "Pin: release o=LP-PPA-git-core\n"
    "Pin-Priority: -1\n"
)
# The real tools the installer, lib.sh and the fakes call. Only these and the fakes are on PATH,
# so the machine's own apt-get, dpkg-query and git are never reached.
REAL_TOOLS = (
    "bash", "sh", "env", "mktemp", "install", "tee", "chmod", "mv", "rm", "cat", "grep", "awk",
    "dirname", "gpg", "dpkg",
)

FAKES = {
    "sudo": r'''echo "sudo $*" >> "$CALL_LOG"
exec "$@"''',
    "curl": r'''echo "curl $*" >> "$CALL_LOG"
[[ "${CURL_FAILS:-}" != 1 ]] || exit 22
case "${!#}" in
    https://keyserver.ubuntu.com/pks/lookup*) cat "$SERVED_KEY" ;;
    *) exit 22 ;;
esac''',
    # Answers the one query the installer makes, from one file per installed package.
    "dpkg-query": r'''echo "dpkg-query $*" >> "$CALL_LOG"
[[ "$1 $2" == "-W -f=\${db:Status-Status} \${Version}" ]] || { echo "fake dpkg-query: unexpected call: $*" >&2; exit 2; }
if [[ ! -f "$PKG_STATE/$3" ]]; then
    echo "dpkg-query: no packages found matching $3" >&2
    exit 1
fi
printf 'installed %s' "$(<"$PKG_STATE/$3")"''',
    # apt's refusal of a downgrade without --allow-downgrades, by dpkg's own comparison.
    "apt-get": r'''echo "apt-get $*" >> "$CALL_LOG"
[[ "${1:-}" == update && $# == 2 && "$2" == -qq ]] && exit 0
[[ "${1:-}" == install ]] || { echo "fake apt-get: unexpected call: $*" >&2; exit 100; }
echo "apt-get-saw DEBIAN_FRONTEND=${DEBIAN_FRONTEND:-} NEEDRESTART_MODE=${NEEDRESTART_MODE:-}" >> "$CALL_LOG"
allow_downgrades=0
for argument in "$@"; do
    [[ "$argument" == --allow-downgrades ]] && allow_downgrades=1
done
for argument in "${@:2}"; do
    case "$argument" in
        -*) ;;
        *=*)
            package="${argument%%=*}" version="${argument#*=}"
            if [[ -f "$PKG_STATE/$package" ]] && dpkg --compare-versions "$(<"$PKG_STATE/$package")" gt "$version" &&
                (( ! allow_downgrades )); then
                echo "E: Packages were downgraded and -y was used without --allow-downgrades." >&2
                exit 100
            fi
            ;;
        *) echo "fake apt-get: no version for $argument" >&2; exit 100 ;;
    esac
done
for argument in "${@:2}"; do
    [[ "$argument" == *=* ]] && printf '%s\n' "${APT_INSTALLS_VERSION:-${argument#*=}}" > "$PKG_STATE/${argument%%=*}"
done
exit 0''',
    "apt-cache": r'''echo "apt-cache $*" >> "$CALL_LOG"
[[ "$*" == "policy git" ]] || { echo "fake apt-cache: unexpected call: $*" >&2; exit 100; }
printf 'git:\n  Installed: %s\n  Candidate: %s\n  Version table:\n' "$(cat "$PKG_STATE/git" 2>/dev/null || echo '(none)')" "$APT_CANDIDATE"''',
}

# The installed git, as Ubuntu and the PPA print it: the upstream version alone.
GIT = r'''version="$(<"$PKG_STATE/git")"
version="${version#*:}"
echo "git version ${version%%-*}"'''


def write_command(directory: Path, name: str, body: str) -> None:
    """Write an executable bash fake into *directory*."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    _ = path.write_text(f"#!/bin/bash\nset -euo pipefail\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def real_tool(name: str) -> str:
    """The system's own binary, not a mise shim or a dotfiles shim that may be another program."""
    found = shutil.which(name, path="/usr/bin:/bin") or shutil.which(name)
    if found is None:
        raise unittest.SkipTest(f"requires {name}")
    return found


def gpg(home: Path, *arguments: str) -> str:
    result = subprocess.run(
        [real_tool("gpg"), "--homedir", str(home), "--batch", *arguments],
        capture_output=True, text=True, timeout=60, check=False,
    )
    if result.returncode != 0:
        raise AssertionError(f"gpg {' '.join(arguments)}: {result.stderr}")
    return result.stdout


@final
class Machine:
    """A temporary directory with the installer, the fakes, the real tools and INSTALL_ROOT."""

    def __init__(self, fingerprint: str, served_key: str) -> None:
        tools_found = {name: real_tool(name) for name in REAL_TOOLS}
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        installers = self.root / "dotfiles" / "installers"
        installers.mkdir(parents=True)
        self.installer = installers / "git.sh"
        text = INSTALLER.read_text(encoding="utf-8")
        pinned = re.sub(r"^GIT_PPA_KEY_FINGERPRINT=\S+$", f"GIT_PPA_KEY_FINGERPRINT={fingerprint}", text,
                        count=1, flags=re.MULTILINE)
        if pinned == text:
            raise AssertionError("installers/git.sh pins no GIT_PPA_KEY_FINGERPRINT")
        _ = self.installer.write_text(pinned, encoding="utf-8")
        _ = shutil.copy2(LIBRARY, installers / "lib.sh")

        self.bin_dir = self.root / "bin"
        for name, body in FAKES.items():
            write_command(self.bin_dir, name, body)
        tools = self.root / "tools"
        tools.mkdir()
        for name, found in tools_found.items():
            (tools / name).symlink_to(found)

        self.log = self.root / "calls.log"
        self.pkg_state = self.root / "packages"
        self.pkg_state.mkdir()
        self.served_key = self.root / "served-key.asc"
        _ = self.served_key.write_text(served_key, encoding="utf-8")
        self.install_root = self.root / "install-root"
        write_command(self.install_root / "usr/bin", "git", GIT)
        self.os_release = self.install_root / "etc/os-release"
        self.os_release.parent.mkdir(parents=True, exist_ok=True)
        _ = self.os_release.write_text(
            "ID=ubuntu\nVERSION_CODENAME=noble\nUBUNTU_CODENAME=noble\n", encoding="utf-8"
        )
        self.apt_dir = self.install_root / "etc/apt"
        self.preferences = self.apt_dir / "preferences.d/git-core-ppa.pref"
        self.sources = self.apt_dir / "sources.list.d/git-core-ppa.sources"
        self.keyring = self.apt_dir / "keyrings/git-core-ppa.asc"
        self.env = {
            "HOME": str(self.root),
            "USER": "tester",
            "PATH": f"{self.bin_dir}:{tools}",
            "INSTALL_ROOT": str(self.install_root),
            "TMPDIR": str(self.root),
            "CALL_LOG": str(self.log),
            "PKG_STATE": str(self.pkg_state),
            "SERVED_KEY": str(self.served_key),
            "APT_CANDIDATE": VERSION,
        }

    def close(self) -> None:
        self.temp_dir.cleanup()

    def install(self, **env: str) -> subprocess.CompletedProcess[str]:
        """Run the installer once; the call log holds only this run's calls."""
        self.log.unlink(missing_ok=True)
        return subprocess.run(
            ["bash", str(self.installer)],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []

    def calls_of(self, prefix: str) -> list[str]:
        return [call for call in self.calls() if call.startswith(prefix)]

    def set_installed(self, version: str, *packages: str) -> None:
        for package in packages or ("git", "git-man"):
            _ = (self.pkg_state / package).write_text(version + "\n", encoding="utf-8")

    def installed(self, package: str) -> str | None:
        path = self.pkg_state / package
        return path.read_text(encoding="utf-8").strip() if path.exists() else None

    def write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(text, encoding="utf-8")


class GitInstallerCase(unittest.TestCase):
    """Two real keys: the PPA's stand-in, whose fingerprint the installer copy pins, and another."""

    keys: ClassVar[Path]
    key: ClassVar[str]
    fingerprint: ClassVar[str]
    other_key: ClassVar[str]

    @classmethod
    @override
    def setUpClass(cls) -> None:
        cls.keys = Path(tempfile.mkdtemp())
        exported: list[tuple[str, str]] = []
        for name in ("ppa", "other"):
            home = cls.keys / name
            home.mkdir(mode=0o700)
            try:
                _ = gpg(home, "--passphrase", "", "--quick-gen-key", f"{name} <{name}@example.invalid>",
                        "ed25519", "sign", "never")
                listing = gpg(home, "--with-colons", "--list-keys")
                fingerprint = next(line.split(":")[9] for line in listing.splitlines() if line.startswith("fpr:"))
                exported.append((gpg(home, "--armor", "--export"), fingerprint))
            finally:
                _ = subprocess.run([real_tool("gpgconf"), "--homedir", str(home), "--kill", "all"],
                                   capture_output=True, check=False)
        (cls.key, cls.fingerprint), (cls.other_key, _) = exported

    @classmethod
    @override
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.keys, ignore_errors=True)

    def machine(self, served_key: str | None = None) -> Machine:
        machine = Machine(self.fingerprint, self.key if served_key is None else served_key)
        self.addCleanup(machine.close)
        return machine

    def assert_ok(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def assert_failed(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def assert_mode(self, path: Path, mode: int) -> None:
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode, path)

    def assert_last_line(self, result: subprocess.CompletedProcess[str], version: str) -> None:
        upstream = version.split(":", 1)[1].split("-", 1)[0]
        self.assertEqual(result.stdout.splitlines()[-1], f"git.sh: git version {upstream} (package git {version})")


class Install(GitInstallerCase):
    def test_ubuntus_git_becomes_the_ppas_build_of_the_line(self) -> None:
        """sami-devbox before: Ubuntu's 2.43. The key, the source and the pin, then exactly that pair."""
        m = self.machine()
        m.set_installed(UBUNTU_VERSION)

        result = m.install()

        self.assert_ok(result)
        calls = m.calls()
        self.assertEqual(m.calls_of("curl "), [f"curl -fsSL --retry 3 {KEYSERVER}{self.fingerprint}"], calls)
        self.assertEqual(m.calls_of("apt-get install"), [INSTALL], calls)
        self.assertFalse(any("--allow-downgrades" in call for call in calls), calls)
        self.assertLess(calls.index("apt-get update -qq"), calls.index(INSTALL))
        self.assertIn("apt-get-saw DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l", calls)
        self.assertEqual(m.keyring.read_text(encoding="utf-8").strip(), self.key.strip())
        self.assertEqual(m.sources.read_text(encoding="utf-8"), SOURCES_TEXT)
        self.assertEqual(m.preferences.read_text(encoding="utf-8"), PREFERENCES_TEXT)
        for path in (m.keyring, m.sources, m.preferences):
            self.assert_mode(path, 0o644)
        self.assertEqual(m.installed("git"), VERSION)
        self.assertEqual(m.installed("git-man"), VERSION)
        self.assert_last_line(result, VERSION)

    def test_a_second_run_changes_nothing(self) -> None:
        m = self.machine()
        m.set_installed(UBUNTU_VERSION)
        self.assert_ok(m.install())
        files = (m.keyring, m.sources, m.preferences)
        before = [(path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns) for path in files]

        result = m.install()

        self.assert_ok(result)
        self.assertEqual([(path.read_bytes(), path.stat().st_ino, path.stat().st_mtime_ns) for path in files], before)
        for command in ("sudo ", "curl ", "apt-get ", "apt-cache "):
            self.assertEqual(m.calls_of(command), [], command)
        self.assertIn(f"git {VERSION} is at {GIT_LINE} already", result.stdout)
        self.assert_last_line(result, VERSION)

    def test_an_earlier_point_release_of_the_line_stays(self) -> None:
        """apt-get upgrade takes the line's point releases; the installer does not chase them."""
        m = self.machine()
        m.set_installed(POINT_RELEASE)

        result = m.install()

        self.assert_ok(result)
        self.assertEqual(m.calls_of("apt-get "), [])
        self.assertEqual(m.installed("git"), POINT_RELEASE)
        self.assert_last_line(result, POINT_RELEASE)

    def test_no_git_installs_it(self) -> None:
        m = self.machine()

        result = m.install()

        self.assert_ok(result)
        self.assertEqual(m.calls_of("apt-get install"), [INSTALL])
        self.assertEqual(m.installed("git"), VERSION)

    def test_a_derivative_of_ubuntu_uses_its_ubuntu_codename(self) -> None:
        m = self.machine()
        _ = m.os_release.write_text(
            'ID=pop\nID_LIKE="ubuntu debian"\nVERSION_CODENAME=noble\nUBUNTU_CODENAME=noble\n', encoding="utf-8"
        )
        m.set_installed(UBUNTU_VERSION)

        result = m.install()

        self.assert_ok(result)
        self.assertEqual(m.sources.read_text(encoding="utf-8"), SOURCES_TEXT)
        self.assertEqual(m.installed("git"), VERSION)

    def test_a_stale_keyring_is_replaced_by_the_pinned_key(self) -> None:
        m = self.machine()
        m.set_installed(UBUNTU_VERSION)
        m.write(m.keyring, self.other_key)

        result = m.install()

        self.assert_ok(result)
        self.assertEqual(len(m.calls_of("curl ")), 1, m.calls())
        self.assertEqual(m.keyring.read_text(encoding="utf-8").strip(), self.key.strip())

    def test_an_existing_ppa_entry_is_kept_and_gets_no_second(self) -> None:
        """add-apt-repository's entry: no keyring, no source of ours; the pin and the install still."""
        entries = (
            ("sources.list.d/git-core-ubuntu-ppa-noble.sources",
             "Types: deb\nURIs: https://ppa.launchpadcontent.net/git-core/ppa/ubuntu/\nSuites: noble\n"
             + "Components: main\nSigned-By: /etc/apt/trusted.gpg.d/git-core.gpg\n"),
            ("sources.list.d/git-core-ubuntu-ppa-jammy.list",
             "deb [signed-by=/etc/apt/trusted.gpg.d/git-core.gpg] "
             + "https://ppa.launchpad.net/git-core/ppa/ubuntu noble main\n"),
        )
        for name, text in entries:
            with self.subTest(entry=name):
                m = self.machine()
                m.set_installed(UBUNTU_VERSION)
                theirs = m.apt_dir / name
                m.write(theirs, text)

                result = m.install()

                self.assert_ok(result)
                self.assertIn(f"apt reads ppa:git-core/ppa from {theirs} already", result.stdout)
                self.assertEqual(theirs.read_text(encoding="utf-8"), text)
                self.assertFalse(m.sources.exists())
                self.assertFalse(m.keyring.exists())
                self.assertEqual(m.calls_of("curl "), [])
                self.assertEqual(m.preferences.read_text(encoding="utf-8"), PREFERENCES_TEXT)
                self.assertEqual(m.calls_of("apt-get install"), [INSTALL])

    def test_a_commented_or_source_only_ppa_line_is_no_entry(self) -> None:
        """Neither gives apt the PPA's binary packages, so the installer writes its own source."""
        for line in ("# deb https://ppa.launchpadcontent.net/git-core/ppa/ubuntu noble main\n",
                     "deb-src https://ppa.launchpadcontent.net/git-core/ppa/ubuntu noble main\n"):
            with self.subTest(line=line):
                m = self.machine()
                m.set_installed(UBUNTU_VERSION)
                m.write(m.apt_dir / "sources.list", line)

                result = m.install()

                self.assert_ok(result)
                self.assertEqual(m.sources.read_text(encoding="utf-8"), SOURCES_TEXT)


class Refusals(GitInstallerCase):
    def test_a_newer_git_fails_and_changes_nothing(self) -> None:
        m = self.machine()
        m.set_installed(NEWER_VERSION)

        result = m.install()

        self.assert_failed(result)
        self.assertIn(f"git {NEWER_VERSION} is installed, newer than {GIT_LINE}", result.stderr)
        self.assertIn("never downgrades", result.stderr)
        self.assertFalse(m.apt_dir.exists())
        for command in ("sudo ", "curl ", "apt-get ", "apt-cache "):
            self.assertEqual(m.calls_of(command), [], command)
        self.assertEqual(m.installed("git"), NEWER_VERSION)

    def test_a_key_with_another_fingerprint_is_not_written(self) -> None:
        m = self.machine(served_key=self.other_key)
        m.set_installed(UBUNTU_VERSION)

        result = m.install()

        self.assert_failed(result)
        self.assertIn(f"did not return the one key {self.fingerprint}", result.stderr)
        self.assertFalse(m.apt_dir.exists())
        self.assertEqual(m.calls_of("apt-get "), [])

    def test_two_keys_where_one_is_pinned_are_not_written(self) -> None:
        m = self.machine(served_key=self.key + self.other_key)
        m.set_installed(UBUNTU_VERSION)

        result = m.install()

        self.assert_failed(result)
        self.assertFalse(m.keyring.exists())
        self.assertEqual(m.calls_of("apt-get "), [])

    def test_a_failed_download_writes_nothing(self) -> None:
        m = self.machine()
        m.set_installed(UBUNTU_VERSION)

        result = m.install(CURL_FAILS="1")

        self.assert_failed(result)
        self.assertFalse(m.apt_dir.exists())
        self.assertEqual(m.calls_of("apt-get "), [])

    def test_a_ppa_past_the_line_installs_nothing(self) -> None:
        """The PPA has moved on, so its builds are pinned away and apt offers Ubuntu's git."""
        for candidate in (UBUNTU_VERSION, NEWER_VERSION, "(none)"):
            with self.subTest(candidate=candidate):
                m = self.machine()
                m.set_installed(UBUNTU_VERSION)

                result = m.install(APT_CANDIDATE=candidate)

                self.assert_failed(result)
                self.assertIn(f"apt offers git {candidate}, not {GIT_LINE}", result.stderr)
                self.assertEqual(m.calls_of("apt-get install"), [])
                self.assertEqual(m.installed("git"), UBUNTU_VERSION)

    def test_a_git_that_cannot_print_its_version_fails_the_install(self) -> None:
        m = self.machine()
        m.set_installed(VERSION)
        write_command(m.install_root / "usr/bin", "git", "exit 71")

        result = m.install()

        self.assert_failed(result)
        self.assertNotIn("(package git", result.stdout)

    def test_another_version_after_apt_get_fails(self) -> None:
        m = self.machine()
        m.set_installed(UBUNTU_VERSION)

        result = m.install(APT_INSTALLS_VERSION=POINT_RELEASE)

        self.assert_failed(result)
        self.assertIn(f"git is {POINT_RELEASE}, not {VERSION}", result.stderr)

    def test_not_ubuntu_writes_nothing(self) -> None:
        m = self.machine()
        _ = m.os_release.write_text("ID=debian\nVERSION_CODENAME=trixie\n", encoding="utf-8")
        m.set_installed(UBUNTU_VERSION)

        result = m.install()

        self.assert_failed(result)
        self.assertIn("neither Ubuntu's nor one built on it", result.stderr)
        self.assertFalse(m.apt_dir.exists())
        self.assertEqual(m.calls_of("apt-get "), [])

    def test_no_apt_get_skips_everything(self) -> None:
        m = self.machine()
        (m.bin_dir / "apt-get").unlink()

        result = m.install()

        self.assert_ok(result)
        self.assertEqual(result.stdout, "")
        self.assertEqual(m.calls(), [])


class Pins(unittest.TestCase):
    def test_the_pinned_fingerprint_is_a_whole_v4_fingerprint(self) -> None:
        text = INSTALLER.read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^GIT_PPA_KEY_FINGERPRINT=[0-9A-F]{40}$")
        self.assertRegex(GIT_LINE, r"^[0-9]+\.[0-9]+$")


if __name__ == "__main__":
    _ = unittest.main()
