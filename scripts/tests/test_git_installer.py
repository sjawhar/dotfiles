#!/usr/bin/env python3
"""Tests for installers/git.sh: git at the one release shims/git reads as, from ppa:git-core/ppa where
sudo needs no password, else conda-forge's build of it through mise, linked into the checkout's bin/.

The installer runs with a PATH of fakes and real tools only. Each fake (sudo, curl, apt-get,
apt-cache, dpkg-query, mise) writes one line per call to a log; the fake sudo runs its command as the
test user (`sudo -n` fails when SUDO_NEEDS_PASSWORD=1), the fake mise installs a git that prints
CONDA_GIT_VERSION, and the git at INSTALL_ROOT/usr/bin/git prints the version the fake dpkg-query has.
gpg, dpkg (only --compare-versions), mktemp, install, tee, mv, grep and awk are real. The keys are
real OpenPGP keys this test makes, and the installer copy pins the first one's fingerprint in
place of the PPA's. Every path the installer writes or reads is under INSTALL_ROOT, a temporary
directory, or HOME and the copy's checkout, which are in the same one.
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
USER_VERSION_MATCH = re.search(r"^GIT_USER_VERSION=(\S+)$", INSTALLER.read_text(encoding="utf-8"), re.MULTILINE)
GIT_USER_VERSION = USER_VERSION_MATCH.group(1) if USER_VERSION_MATCH else f"{GIT_LINE}.1"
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
    "dirname", "gpg", "dpkg", "ln", "readlink", "mkdir", "cmp", "true",
)

FAKES = {
    "sudo": r'''echo "sudo $*" >> "$CALL_LOG"
if [[ "${1:-}" == -n ]]; then
    shift
    if [[ "${SUDO_NEEDS_PASSWORD:-}" == 1 ]]; then
        echo "sudo: a password is required" >&2
        exit 1
    fi
fi
exec "$@"''',
    # mise's conda backend: `latest conda:git@LINE` prints CONDA_LATEST, `install [--force] conda:git@V`
    # puts a git that prints CONDA_GIT_VERSION (V unless set) under MISE_DATA_DIR (an install already
    # there stays unless --force, as mise's does), and `where conda:git@V` names that directory. Each
    # call logs its directory too.
    "mise": r'''echo "mise $* MISE_DATA_DIR=${MISE_DATA_DIR:-} PWD=$PWD" >> "$CALL_LOG"
[[ "${MISE_FAILS:-}" != 1 ]] || { echo "mise ERROR fake failure" >&2; exit 1; }
command="$1" force=0 tool=""
shift
for argument in "$@"; do
    case "$argument" in
        --force) force=1 ;;
        conda:git@*) tool="$argument" ;;
        *) echo "fake mise: unexpected argument: $argument" >&2; exit 2 ;;
    esac
done
[[ -n "$tool" ]] || { echo "fake mise: no tool" >&2; exit 2; }
dir="$MISE_DATA_DIR/installs/conda-git/${tool#conda:git@}"
case "$command" in
    latest) [[ -z "$CONDA_LATEST" ]] || printf '%s\n' "$CONDA_LATEST" ;;
    install)
        if [[ ! -d "$dir" || "$force" == 1 ]]; then
            mkdir -p "$dir/bin"
            printf '#!/bin/bash\necho "git version %s"\n' "${CONDA_GIT_VERSION:-${tool#conda:git@}}" > "$dir/bin/git"
            chmod +x "$dir/bin/git"
        fi ;;
    where) [[ -d "$dir" ]] || { echo "mise ERROR $tool is not installed" >&2; exit 1; }; echo "$dir" ;;
    *) echo "fake mise: unexpected call: $command" >&2; exit 2 ;;
esac''',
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
            "CONDA_LATEST": GIT_USER_VERSION,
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


USER_DATA = Path(".local/share/dotfiles-git")


class UserBuild(GitInstallerCase):
    """Sami's laptop on 2026-12-21: Ubuntu's 2.43, and sudo asks for a password."""

    @staticmethod
    def link(m: Machine) -> Path:
        return m.root / "dotfiles" / "bin" / "git"

    @staticmethod
    def build(m: Machine, version: str = GIT_USER_VERSION) -> Path:
        return m.root / USER_DATA / "installs" / "conda-git" / version / "bin" / "git"

    @staticmethod
    def mise_call(m: Machine, command: str) -> str:
        """How the fake mise logs COMMAND run with the user build's data directory, in the checkout."""
        return f"mise {command} MISE_DATA_DIR={m.root / USER_DATA} PWD={m.root / 'dotfiles'}"

    def test_where_sudo_needs_a_password_an_older_git_gets_the_conda_forge_build(self) -> None:
        m = self.machine()
        m.set_installed(UBUNTU_VERSION)

        result = m.install(SUDO_NEEDS_PASSWORD="1")

        self.assert_ok(result)
        self.assertEqual(m.calls_of("sudo "), ["sudo -n true"])
        for command in ("curl ", "apt-get ", "apt-cache "):
            self.assertEqual(m.calls_of(command), [], command)
        where = self.mise_call(m, f"where conda:git@{GIT_USER_VERSION}")
        self.assertEqual(m.calls_of("mise "), [self.mise_call(m, f"latest conda:git@{GIT_LINE}"), where,
                                               self.mise_call(m, f"install --force conda:git@{GIT_USER_VERSION}"), where])
        self.assertEqual(self.link(m).readlink(), self.build(m))
        self.assertFalse(m.apt_dir.exists())
        self.assertEqual(m.installed("git"), UBUNTU_VERSION)
        self.assertEqual(result.stdout.splitlines()[-1],
                         f"git.sh: git version {GIT_USER_VERSION} (conda-forge's build, linked as {self.link(m)})")

    def test_a_second_run_keeps_the_link_and_the_build(self) -> None:
        m = self.machine()
        m.set_installed(UBUNTU_VERSION)
        self.assert_ok(m.install(SUDO_NEEDS_PASSWORD="1"))
        before = (self.link(m).lstat().st_ino, self.build(m).stat().st_ino, self.build(m).stat().st_mtime_ns)

        result = m.install(SUDO_NEEDS_PASSWORD="1")

        self.assert_ok(result)
        self.assertEqual(m.calls_of("mise install"), [])
        self.assertEqual((self.link(m).lstat().st_ino, self.build(m).stat().st_ino, self.build(m).stat().st_mtime_ns),
                         before)
        self.assertEqual(self.link(m).readlink(), self.build(m))

    def test_a_later_point_release_of_the_line_replaces_the_build(self) -> None:
        """As the PPA's pin takes the line's point releases, a run takes conda-forge's newest one."""
        m = self.machine()
        m.set_installed(UBUNTU_VERSION)
        self.assert_ok(m.install(SUDO_NEEDS_PASSWORD="1"))
        later = f"{GIT_LINE}.99"

        result = m.install(SUDO_NEEDS_PASSWORD="1", CONDA_LATEST=later)

        self.assert_ok(result)
        self.assertEqual(m.calls_of("mise install"), [self.mise_call(m, f"install --force conda:git@{later}")])
        self.assertEqual(self.link(m).readlink(), self.build(m, later))
        self.assertEqual(result.stdout.splitlines()[-1],
                         f"git.sh: git version {later} (conda-forge's build, linked as {self.link(m)})")

    def test_a_newest_release_off_the_line_or_below_the_floor_links_nothing(self) -> None:
        floor = GIT_USER_VERSION.split(".")
        below = ".".join([*floor[:2], str(int(floor[2]) - 1)]) if int(floor[2]) > 0 else f"{GIT_LINE}rc"
        for latest in ("", below, f"{NEXT_LINE}.0"):
            with self.subTest(latest=latest):
                m = self.machine()
                m.set_installed(UBUNTU_VERSION)

                result = m.install(SUDO_NEEDS_PASSWORD="1", CONDA_LATEST=latest)

                self.assert_failed(result)
                self.assertIn(f'mise names "{latest}" as conda-forge\'s newest git {GIT_LINE}', result.stderr)
                self.assertEqual(m.calls_of("mise install"), [])
                self.assertFalse(self.link(m).is_symlink())

    def test_a_build_there_that_prints_another_version_is_installed_again(self) -> None:
        m = self.machine()
        m.set_installed(UBUNTU_VERSION)
        write_command(self.build(m).parent, "git", 'echo "git version 0.0.1"')

        result = m.install(SUDO_NEEDS_PASSWORD="1")

        self.assert_ok(result)
        self.assertEqual(m.calls_of("mise install"),
                         [self.mise_call(m, f"install --force conda:git@{GIT_USER_VERSION}")])
        self.assertEqual(self.link(m).readlink(), self.build(m))
        self.assertEqual(subprocess.run([str(self.build(m)), "--version"], capture_output=True, text=True,
                                        check=True).stdout.strip(), f"git version {GIT_USER_VERSION}")

    def test_an_older_newest_release_keeps_the_newer_linked_build(self) -> None:
        m = self.machine()
        m.set_installed(UBUNTU_VERSION)
        later = f"{GIT_LINE}.99"
        self.assert_ok(m.install(SUDO_NEEDS_PASSWORD="1", CONDA_LATEST=later))

        result = m.install(SUDO_NEEDS_PASSWORD="1")

        self.assert_ok(result)
        self.assertIn(f"mise names git {GIT_USER_VERSION}, older than the linked git {later}; kept {later}", result.stdout)
        self.assertEqual(m.calls_of("mise install"), [])
        self.assertEqual(self.link(m).readlink(), self.build(m, later))

    def test_when_mise_names_no_release_a_rerun_keeps_the_linked_build(self) -> None:
        """Also when mise fails outright, or the data directory moved: nothing else is asked of mise."""
        for env in ({"CONDA_LATEST": ""}, {"MISE_FAILS": "1"}, {"CONDA_LATEST": "", "XDG_DATA_HOME": "elsewhere"}):
            with self.subTest(env=env):
                m = self.machine()
                m.set_installed(UBUNTU_VERSION)
                self.assert_ok(m.install(SUDO_NEEDS_PASSWORD="1"))
                if "XDG_DATA_HOME" in env:
                    env = {**env, "XDG_DATA_HOME": str(m.root / env["XDG_DATA_HOME"])}

                result = m.install(SUDO_NEEDS_PASSWORD="1", **env)

                self.assert_ok(result)
                self.assertIn(f"kept the linked git {GIT_USER_VERSION}", result.stderr)
                self.assertEqual([call.split(" MISE_DATA_DIR=")[0] for call in m.calls_of("mise ")],
                                 [f"mise latest conda:git@{GIT_LINE}"])
                self.assertEqual(self.link(m).readlink(), self.build(m))
                self.assertEqual(result.stdout.splitlines()[-1],
                                 f"git.sh: git version {GIT_USER_VERSION} (conda-forge's build, linked as {self.link(m)})")

    def test_a_linked_build_that_is_gone_or_wrong_is_installed_again(self) -> None:
        for damage in ("gone", "wrong"):
            with self.subTest(damage=damage):
                m = self.machine()
                m.set_installed(UBUNTU_VERSION)
                self.assert_ok(m.install(SUDO_NEEDS_PASSWORD="1"))
                if damage == "gone":
                    shutil.rmtree(m.root / USER_DATA)
                else:
                    write_command(self.build(m).parent, "git", 'echo "git version 0.0.1"')

                result = m.install(SUDO_NEEDS_PASSWORD="1")

                self.assert_ok(result)
                self.assertEqual(m.calls_of("mise install"),
                                 [self.mise_call(m, f"install --force conda:git@{GIT_USER_VERSION}")])
                self.assertEqual(self.link(m).readlink(), self.build(m))
                self.assertEqual(subprocess.run([str(self.link(m)), "--version"], capture_output=True, text=True,
                                                check=True).stdout.strip(), f"git version {GIT_USER_VERSION}")

    def test_a_linked_build_off_the_line_is_not_kept_when_mise_fails(self) -> None:
        """A build of an earlier line, as after GIT_LINE moves, or one below the floor: no fallback to it."""
        for release in ("2.55.9", ".".join([*GIT_USER_VERSION.split(".")[:2], "0"])):
            if release == GIT_USER_VERSION:
                continue
            with self.subTest(release=release):
                m = self.machine()
                m.set_installed(UBUNTU_VERSION)
                old = self.build(m, release)
                write_command(old.parent, "git", f'echo "git version {release}"')
                self.link(m).parent.mkdir(parents=True)
                self.link(m).symlink_to(old)

                result = m.install(SUDO_NEEDS_PASSWORD="1", MISE_FAILS="1")

                self.assert_failed(result)
                self.assertIn("linked nothing", result.stderr)
                self.assertEqual(self.link(m).readlink(), old)

    def test_where_sudo_needs_no_password_the_ppa_build_comes_as_before(self) -> None:
        m = self.machine()
        m.set_installed(UBUNTU_VERSION)

        result = m.install()

        self.assert_ok(result)
        self.assertEqual(m.calls_of("mise "), [])
        self.assertEqual(m.installed("git"), VERSION)
        self.assertFalse(self.link(m).exists())

    def test_once_the_package_is_at_the_line_the_link_goes(self) -> None:
        """A machine that gained passwordless sudo: the shell then runs the package's git, not the link."""
        m = self.machine()
        m.set_installed(UBUNTU_VERSION)
        self.assert_ok(m.install(SUDO_NEEDS_PASSWORD="1"))
        self.assertTrue(self.link(m).is_symlink())

        result = m.install()

        self.assert_ok(result)
        self.assertEqual(m.installed("git"), VERSION)
        self.assertFalse(self.link(m).is_symlink())
        self.assertIn(f"removed {self.link(m)}, the link to conda-forge's build", result.stdout)
        self.assert_last_line(result, VERSION)

    def test_a_link_of_someone_elses_stays(self) -> None:
        """Another git, also one kept in the user build's data directory but not a build mise made there."""
        for other in (Path("my-git"), USER_DATA / "my-git"):
            with self.subTest(other=other):
                m = self.machine()
                m.set_installed(UBUNTU_VERSION)
                target = m.root / other
                write_command(target.parent, target.name, 'echo "git version 9.9.9"')
                self.link(m).parent.mkdir(parents=True)
                self.link(m).symlink_to(target)

                self.assert_ok(m.install())

                self.assertEqual(self.link(m).readlink(), target)

    def test_the_link_goes_also_after_the_data_directory_moved(self) -> None:
        m = self.machine()
        m.set_installed(UBUNTU_VERSION)
        self.assert_ok(m.install(SUDO_NEEDS_PASSWORD="1"))
        self.assertTrue(self.link(m).is_symlink())

        self.assert_ok(m.install(XDG_DATA_HOME=str(m.root / "elsewhere")))

        self.assertFalse(self.link(m).is_symlink())

    def test_another_distribution_gets_the_user_build_too(self) -> None:
        """The PPA is Ubuntu's; conda-forge's build needs no particular distribution."""
        m = self.machine()
        _ = m.os_release.write_text("ID=debian\nVERSION_CODENAME=trixie\n", encoding="utf-8")
        m.set_installed(UBUNTU_VERSION)

        result = m.install(SUDO_NEEDS_PASSWORD="1")

        self.assert_ok(result)
        self.assertEqual(self.link(m).readlink(), self.build(m))

    def test_a_git_at_the_line_asks_for_neither(self) -> None:
        m = self.machine()
        m.set_installed(VERSION)
        m.write(m.sources, SOURCES_TEXT)
        m.write(m.preferences, PREFERENCES_TEXT)
        m.write(m.keyring, self.key)

        result = m.install(SUDO_NEEDS_PASSWORD="1")

        self.assert_ok(result)
        for command in ("sudo ", "mise ", "apt-get "):
            self.assertEqual(m.calls_of(command), [], command)
        self.assertIn(f"git {VERSION} is at {GIT_LINE} already", result.stdout)

    def test_a_build_of_another_release_or_a_failed_install_links_nothing(self) -> None:
        for env, said in (({"CONDA_GIT_VERSION": "2.55.0"}, f"not git version {GIT_USER_VERSION}"),
                          ({"MISE_FAILS": "1"}, "mise ERROR fake failure")):
            with self.subTest(env=env):
                m = self.machine()
                m.set_installed(UBUNTU_VERSION)

                result = m.install(SUDO_NEEDS_PASSWORD="1", **env)

                self.assert_failed(result)
                self.assertIn(said, result.stderr)
                self.assertFalse(self.link(m).is_symlink())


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

    def test_the_conda_forge_build_is_a_release_of_the_line(self) -> None:
        self.assertRegex(INSTALLER.read_text(encoding="utf-8"),
                         rf"(?m)^GIT_USER_VERSION={re.escape(GIT_LINE)}\.[0-9]+$")


if __name__ == "__main__":
    _ = unittest.main()
