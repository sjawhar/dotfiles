#!/usr/bin/env python3
"""A shim finds its real binary whatever HOME and PATH its caller set.

A Legion test pane starts Oh My Pi with exactly two variables: HOME, a temporary directory, and
PATH, `<bin>:/usr/local/bin:/usr/bin:/bin`, where `<bin>/jj` is a link to the jj the test process
found, which on a dotfiles machine is `shims/jj`. Until 2026-11-17 the shim looked past PATH only
at `$HOME/.dotfiles/bin/jj` and `$HOME/.mise/shims/jj`, both under the temporary HOME, so every jj
in such a pane exited 127 with `jj shim: no real jj found on PATH`, and ten pi-legion rows that use
the real binary failed on sami-devbox while CI passed them.

Each case below runs a shim the way that pane does: the environment holds only what the case names,
and the command runs in a cgroup of its own under a task limit and a timeout (`BoundedTestCase.launch`),
so a lookup that finds the shim again fails the case instead of forking without end. The machine
cases need this machine's own install of the pinned tool, under the uid's passwd home, and are
skipped without it; gcloud and bq take a copy on the pane's system dirs first, as their shims do
(sdk_binary), and two more cases drop those copies to reach the SDK fallback on any machine. The
fixture cases build a dotfiles checkout and a mise data dir of their own.

So a shim takes the dotfiles checkout from DOTFILES_DIR, else from its own path (`readlink -f`),
and mise, its configuration and its data dirs from its copy of mise_paths, never through HOME or
the path it was run by. State that the caller's HOME owns (caches, the gh agent config, tmux
sockets) stays under HOME. A shim that adds a lookup adds a case here.
"""
from __future__ import annotations

import os
import pwd
import re
import shutil
import subprocess
import tomllib
import unittest
from pathlib import Path

from bounded_launch import BoundedTestCase

ROOT = Path(__file__).resolve().parents[2]
SHIMS = ROOT / "shims"
PASSWD_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
SYSTEM_PATH = "/usr/local/bin:/usr/bin:/bin"
EXACT = re.compile(r"[0-9][0-9A-Za-z.+-]*")


def pinned_version(tool: str, config: Path = ROOT / "mise.toml") -> str | None:
    """The exact version CONFIG's [tools] pins for TOOL, written as a string or as a table's `version`."""
    pin: object = tomllib.loads(config.read_text(encoding="utf-8")).get("tools", {}).get(tool)
    if isinstance(pin, dict):
        pin = pin.get("version")
    return pin if isinstance(pin, str) and EXACT.fullmatch(pin) else None


def machine_install(tool: str, binary: str) -> Path:
    """BINARY in this machine's install of TOOL at the version this checkout's mise.toml pins, in the
    passwd home's mise data dir, where .bashrc keeps it; the case is skipped without one."""
    pin = pinned_version(tool)
    if pin is None:
        raise unittest.SkipTest(f"mise.toml pins no exact version of {tool}")
    install = PASSWD_HOME / ".mise" / "installs" / re.sub(r"[:/]", "-", tool).replace("@", "") / pin
    for candidate in (install / binary, install / "bin" / binary, *install.glob(f"*/bin/{binary}")):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    raise unittest.SkipTest(f"{tool} {pin} is not installed under {install}")


class MovedHome(BoundedTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()

    def pane(self, shim: Path, name: str, *, path: str | None = None, **extra: str) -> dict[str, str]:
        """A Legion test pane's environment: `<bin>/NAME` a link to SHIM, HOME a temporary directory, PATH
        `<bin>:/usr/local/bin:/usr/bin:/bin` unless PATH is given, and nothing else but EXTRA."""
        (self.bin / name).symlink_to(shim)
        return {"HOME": str(self.home), "PATH": path or f"{self.bin}:{SYSTEM_PATH}", **extra}


class JjInATestPane(MovedHome):
    """shims/jj under a test pane's HOME and PATH runs the jj mise.toml pins."""

    def setUp(self) -> None:
        super().setUp()
        self.real = machine_install("github:sjawhar/jj", "jj")
        self.version = subprocess.run([self.real, "--version"], capture_output=True, text=True, check=True).stdout

    def run_jj(self, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
        return self.launch(["jj", *args], cwd=self.root, env=env)

    def test_a_link_in_the_panes_bin_runs_the_pinned_jj(self) -> None:
        result = self.run_jj(self.pane(SHIMS / "jj", "jj"), "--version")
        self.assertEqual((result.returncode, result.stdout), (0, self.version), result.stderr)

    def test_the_shims_dir_itself_on_path_runs_the_pinned_jj(self) -> None:
        env = {"HOME": str(self.home), "PATH": f"{SHIMS}:{SYSTEM_PATH}"}
        result = self.run_jj(env, "--version")
        self.assertEqual((result.returncode, result.stdout), (0, self.version), result.stderr)

    def test_mises_own_shim_on_path_is_passed_for_the_pinned_jj(self) -> None:
        mise_shims = PASSWD_HOME / ".mise" / "shims"
        if not (mise_shims / "jj").exists():
            self.skipTest(f"no jj in {mise_shims}")
        env = self.pane(SHIMS / "jj", "jj", path=f"{self.bin}:{mise_shims}:{SYSTEM_PATH}")
        result = self.run_jj(env, "--version")
        self.assertEqual((result.returncode, result.stdout), (0, self.version), result.stderr)

    def test_the_pinned_jj_does_real_work_in_the_pane(self) -> None:
        env = self.pane(SHIMS / "jj", "jj", JJ_USER="Moved Home", JJ_EMAIL="moved-home@example.invalid")
        repo = self.root / "repo"
        init = self.run_jj(env, "git", "init", str(repo))
        self.assertEqual(init.returncode, 0, init.stderr)
        log = self.launch(["jj", "log", "--no-graph", "-r", "@", "-T", "author.email()"], cwd=repo, env=env)
        self.assertEqual((log.returncode, log.stdout), (0, "moved-home@example.invalid"), log.stderr)


class GitInATestPane(MovedHome):
    """shims/git reached by a link in a pane's bin runs its hooks from beside itself: until 2026-11-17 it gave git
    `core.hooksPath=<bin>/git-hooks`, which does not exist, so the hooks of an agent's merge never ran."""

    def test_an_agents_merge_gets_its_trailer_from_the_hooks_beside_the_shim(self) -> None:
        session = "01a0fa64-b3a5-7415-b143-c2a338b5da8b"
        env = self.pane(SHIMS / "git", "git", GIT_AUTHOR_NAME="Moved Home", GIT_AUTHOR_EMAIL="moved-home@example.invalid",
                        GIT_COMMITTER_NAME="Moved Home", GIT_COMMITTER_EMAIL="moved-home@example.invalid",
                        GIT_CONFIG_NOSYSTEM="1", OMP_SESSION_ID=session)
        repo = self.root / "repo"
        repo.mkdir()
        for argv in (["git", "init", "-q", "-b", "main"], ["git", "remote", "add", "origin", "https://example.invalid/moved-home.git"],
                     ["git", "commit", "-q", "--allow-empty", "-m", "first"], ["git", "switch", "-q", "-c", "side"],
                     ["git", "commit", "-q", "--allow-empty", "-m", "side"], ["git", "switch", "-q", "main"],
                     ["git", "merge", "-q", "--no-ff", "-m", "merge side", "side"]):
            result = self.launch(argv, cwd=repo, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
        log = self.launch(["git", "log", "-1", "--format=%B"], cwd=repo, env=env)
        self.assertEqual(log.stdout, f"merge side\n\nOmp-Session: {session}\n\n", log.stderr)


class GhInATestPane(MovedHome):
    """shims/gh in an agent session under a moved HOME runs its agent route from the checkout it is in: until
    2026-11-17 it looked for scripts/gh-agent-config under $HOME/.dotfiles and gave no answer at all."""

    def test_auth_status_names_the_placeholder_login_of_the_agent_config(self) -> None:
        result = self.launch(["gh", "auth", "status"], cwd=self.root, env=self.pane(SHIMS / "gh", "gh", LEGION_ROLE="worker"))
        self.assertIn("no-user-login-in-agent-sessions", f"{result.stdout}{result.stderr}")



class JjFixtureCheckout(MovedHome):
    """shims/jj in a dotfiles checkout of the test's own: the pin comes from that checkout's mise.toml,
    found from the shim's own path, never from $HOME/.dotfiles."""

    def setUp(self) -> None:
        super().setUp()
        self.dotfiles = self.root / "dotfiles"
        (self.dotfiles / "shims").mkdir(parents=True)
        shutil.copy2(SHIMS / "jj", self.dotfiles / "shims" / "jj")
        self.data = self.root / "mise-data"
        self.data.mkdir()

    def pin(self, version: str) -> None:
        (self.dotfiles / "mise.toml").write_text(f'[tools]\n"github:sjawhar/jj" = "{version}"  # test pin\n', encoding="utf-8")

    def install(self, version: str) -> Path:
        stub = self.data / "installs" / "github-sjawhar-jj" / version / "jj"
        stub.parent.mkdir(parents=True)
        stub.write_text('#!/bin/sh\necho "STUB jj $*"\n', encoding="utf-8")
        stub.chmod(0o755)
        return stub

    def test_the_checkouts_own_pin_runs_from_the_data_dir(self) -> None:
        self.pin("9.9.9-test")
        self.install("9.9.9-test")
        env = self.pane(self.dotfiles / "shims" / "jj", "jj", MISE_DATA_DIR=str(self.data))
        result = self.launch(["jj", "--version"], cwd=self.root, env=env)
        self.assertEqual((result.returncode, result.stdout), (0, "STUB jj --version\n"), result.stderr)

    def test_no_installed_pin_is_refused_in_one_line_naming_what_was_searched(self) -> None:
        self.pin("9.9.9-test")
        env = self.pane(self.dotfiles / "shims" / "jj", "jj", MISE_DATA_DIR=str(self.data))
        result = self.launch(["jj", "--version"], cwd=self.root, env=env)
        self.assertEqual(result.returncode, 127, result.stderr)
        self.assertEqual(result.stdout, "")
        lines = result.stderr.splitlines()
        self.assertEqual(len(lines), 1, result.stderr)
        self.assertIn("jj shim: no real jj found on PATH", lines[0])
        self.assertIn(env["PATH"], lines[0])
        self.assertIn(str(self.dotfiles / "mise.toml"), lines[0])
        self.assertIn(str(self.data / "installs" / "github-sjawhar-jj" / "9.9.9-test"), lines[0])
        self.assertIn("mise install", lines[0])

    def test_no_pin_is_refused_in_one_line_naming_the_config(self) -> None:
        (self.dotfiles / "mise.toml").write_text('[tools]\nbat = "0.26.1"\n', encoding="utf-8")
        env = self.pane(self.dotfiles / "shims" / "jj", "jj", MISE_DATA_DIR=str(self.data))
        result = self.launch(["jj", "--version"], cwd=self.root, env=env)
        self.assertEqual(result.returncode, 127, result.stderr)
        lines = result.stderr.splitlines()
        self.assertEqual(len(lines), 1, result.stderr)
        self.assertIn("jj shim: no real jj found on PATH", lines[0])
        self.assertIn(f"no exact version of github:sjawhar/jj pinned in {self.dotfiles / 'mise.toml'}", lines[0])


class TmuxTableFixture(MovedHome):
    """shims/tmux in a dotfiles checkout of the test's own runs the tmux that checkout's mise.toml pins in a table of
    its own, [tools."http:tmux"]: mise's http: backend downloads each platform's release asset from the URL the table
    names and asks api.github.com for nothing. The table's version line names the install; nothing else in it does.
    The pane's PATH holds only bash, for the shim's own `#!/usr/bin/env bash`, so the tmux that answers is the pinned
    one past PATH."""

    PLATFORMS = ('platforms.linux-x64   = { url = "https://example.invalid/tmux-linux-x86_64.tar.gz", checksum = "sha256:00" }\n'
                 'platforms.macos-arm64 = { url = "https://example.invalid/tmux-macos-arm64.tar.gz", checksum = "sha256:00" }\n')

    def setUp(self) -> None:
        super().setUp()
        self.dotfiles = self.root / "dotfiles"
        (self.dotfiles / "shims").mkdir(parents=True)
        shutil.copy2(SHIMS / "tmux", self.dotfiles / "shims" / "tmux")
        self.data = self.root / "mise-data"
        stub = self.data / "installs" / "http-tmux" / "9.9.9-test" / "tmux"
        stub.parent.mkdir(parents=True)
        stub.write_text('#!/bin/sh\necho "STUB tmux $*"\n', encoding="utf-8")
        stub.chmod(0o755)
        self.bash_only = self.root / "bash-only"
        self.bash_only.mkdir()
        (self.bash_only / "bash").symlink_to("/bin/bash")
        self.env = self.pane(self.dotfiles / "shims" / "tmux", "tmux", path=f"{self.bin}:{self.bash_only}",
                             MISE_DATA_DIR=str(self.data))

    def run_tmux(self, config: str) -> subprocess.CompletedProcess[str]:
        (self.dotfiles / "mise.toml").write_text(config, encoding="utf-8")
        return self.launch(["tmux", "-V"], cwd=self.root, env=self.env)

    def test_the_tables_version_line_runs_from_the_data_dir(self) -> None:
        result = self.run_tmux(f'[tools]\nbat = "0.26.1"\n\n[tools."http:tmux"]\nversion = "9.9.9-test"\n{self.PLATFORMS}')
        self.assertEqual((result.returncode, result.stdout), (0, "STUB tmux -V\n"), result.stderr)

    def test_a_version_line_below_the_platforms_counts_too(self) -> None:
        result = self.run_tmux(f'[tools."http:tmux"]\n{self.PLATFORMS}version = "9.9.9-test"  # test pin\n')
        self.assertEqual((result.returncode, result.stdout), (0, "STUB tmux -V\n"), result.stderr)

    def test_another_tools_table_and_an_inexact_version_are_no_pin(self) -> None:
        for config in (f'[tools."http:other"]\nversion = "9.9.9-test"\n{self.PLATFORMS}',
                       f'[tools."http:tmux"]\nversion = "latest"\n{self.PLATFORMS}',
                       f'[tools."http:tmux".platforms]\nversion = "9.9.9-test"\n'):
            with self.subTest(config=config):
                result = self.run_tmux(config)
                self.assertEqual(result.returncode, 127, result.stderr)
                self.assertEqual(result.stdout, "")
                lines = result.stderr.splitlines()
                self.assertEqual(len(lines), 1, result.stderr)
                self.assertIn("tmux shim: no real tmux found on PATH", lines[0])
                self.assertIn(f"no exact version of http:tmux pinned in {self.dotfiles / 'mise.toml'}", lines[0])

    def test_a_pinned_version_with_no_install_is_refused_naming_where_it_looked(self) -> None:
        result = self.run_tmux(f'[tools."http:tmux"]\nversion = "9.9.8-test"\n{self.PLATFORMS}')
        self.assertEqual(result.returncode, 127, result.stderr)
        lines = result.stderr.splitlines()
        self.assertEqual(len(lines), 1, result.stderr)
        self.assertIn(str(self.data / "installs" / "http-tmux" / "9.9.8-test"), lines[0])
        self.assertIn("mise install", lines[0])


class CheckoutWithoutMise(MovedHome):
    """A dotfiles checkout other than the installed one, a copy or a worktree, has no bin/mise, since bin/ is not
    committed: a shim there runs the mise that the shims in mise's data dir link to. Until 2026-11-17 it ran
    <checkout>/bin/mise, so in a clean clone every case of SiblingShimsInATestPane that asks mise exited 127."""

    def test_a_shim_runs_the_mise_a_data_dirs_shims_link_to(self) -> None:
        if shutil.which("mise", path=SYSTEM_PATH):
            self.skipTest(f"a mise on {SYSTEM_PATH} answers before the checkout's")
        checkout = self.root / "dotfiles"
        (checkout / "shims").mkdir(parents=True)
        shutil.copy2(SHIMS / "pyright", checkout / "shims" / "pyright")
        stub = self.root / "machine" / "mise"
        stub.parent.mkdir()
        stub.write_text('#!/bin/sh\necho "STUB mise $*"\n', encoding="utf-8")
        stub.chmod(0o755)
        data = self.root / "mise-data"
        (data / "shims").mkdir(parents=True)
        (data / "shims" / "basedpyright").symlink_to(stub)
        env = self.pane(checkout / "shims" / "pyright", "pyright", MISE_DATA_DIR=str(data))
        result = self.launch(["pyright", "--version"], cwd=self.root, env=env)
        self.assertEqual((result.returncode, result.stdout), (0, "STUB mise exec npm:basedpyright -- basedpyright --version\n"),
                         result.stderr)


def machine_mise() -> str:
    """This machine's own mise: the first on the test's PATH, else the installed checkout's."""
    return shutil.which("mise") or str(PASSWD_HOME / ".dotfiles" / "bin" / "mise")


def mise_which(binary: str) -> Path:
    """BINARY as this machine's own mise resolves its pin, under this run's HOME; the case is skipped
    without one."""
    found = subprocess.run([machine_mise(), "which", "-C", "/", binary], capture_output=True, text=True, check=False)
    if found.returncode != 0 or not found.stdout.strip():
        raise unittest.SkipTest(f"mise resolves no {binary} on this machine: {found.stderr.strip()}")
    return Path(found.stdout.strip())


def passwd_home_sdk(binary: str) -> Path:
    """BINARY in the Cloud SDK's documented install location under the passwd home."""
    path = PASSWD_HOME / ".gcloud" / "google-cloud-sdk" / "bin" / binary
    if not os.access(path, os.X_OK):
        raise unittest.SkipTest(f"no Cloud SDK {binary} at {path}")
    return path


def sdk_binary(binary: str) -> Path:
    """BINARY as shims/gcloud and shims/bq find it in a test pane: the first on the pane's system dirs,
    else the Cloud SDK under the passwd home. sami-devbox has Google's apt google-cloud-cli in /usr/bin
    since 2026-12-18 (the snap's gcloud makes a systemd scope per call), so there
    the pane's gcloud and bq are those; a CI runner's copies are removed (.github/actions/dev-box-tools)."""
    found = shutil.which(binary, path=SYSTEM_PATH)
    return Path(found) if found is not None else passwd_home_sdk(binary)


class SiblingShimsInATestPane(MovedHome):
    """Every other shim whose real binary was found through HOME, or past PATH as shims/jj's is, finds
    it under a test pane's HOME and PATH: the first line it prints is the real binary's own, run
    directly in the same environment."""

    def first_line(self, argv: list[str], env: dict[str, str]) -> tuple[int, str, str]:
        result = self.launch(argv, cwd=self.root, env=env)
        return result.returncode, (result.stdout.splitlines() or [""])[0], result.stderr

    def assert_runs_the_real(self, shim: str, real: Path, *args: str, path: str | None = None, **extra: str) -> None:
        env = self.pane(SHIMS / shim, shim, path=path, **extra)
        want = self.first_line([str(real), *args], {"HOME": str(self.home), "PATH": SYSTEM_PATH})
        self.assertEqual(want[0], 0, f"{real} itself failed: {want[2]}")
        got = self.first_line([shim, *args], env)
        self.assertEqual(got[:2], want[:2], got[2])

    def test_gh(self) -> None:
        self.assert_runs_the_real("gh", mise_which("gh"), "--version")

    def test_knives(self) -> None:
        self.assert_runs_the_real("knives", machine_install("github:sjawhar/knives", "knives"), "--version")

    def test_az(self) -> None:
        """az starts a telemetry upload that it does not wait for, and the upload writes under
        HOME/.azure after az exits. The removal of the case's temporary HOME then raced it and failed
        with "Directory not empty: '.azure'" (shims-tests jobs 157495703070, 163992213989 and
        164316137666). HOME's az config turns telemetry off for both runs, so no upload starts."""
        (self.home / ".azure").mkdir()
        (self.home / ".azure" / "config").write_text("[core]\ncollect_telemetry = no\n")
        self.assert_runs_the_real("az", mise_which("az"), "--version")

    def test_ctx(self) -> None:
        """The shim refuses to run the pinned ctx without a memory-graph address (CTX_SERVER, the
        caller's or the private overlay's); a test pane has no overlay, so it brings its own."""
        self.assert_runs_the_real("ctx", mise_which("ctx"), "--version", CTX_SERVER="http://ctx.example.invalid")

    def test_pulumi(self) -> None:
        self.assert_runs_the_real("pulumi", mise_which("pulumi"), "version")

    def test_secrets(self) -> None:
        self.assert_runs_the_real("secrets", mise_which("secrets"), "--help")

    def system_dirs_without_the_sdk(self) -> str:
        """The pane's system dirs as one dir of links to their entries, less gcloud, bq and gsutil."""
        bare = self.root / "system-without-sdk"
        bare.mkdir()
        for directory in SYSTEM_PATH.split(":"):
            for entry in Path(directory).iterdir():
                link = bare / entry.name
                if entry.name not in ("gcloud", "bq", "gsutil") and not link.is_symlink():
                    link.symlink_to(entry)
        return str(bare)

    def test_bq(self) -> None:
        self.assert_runs_the_real("bq", sdk_binary("bq"), "version")

    def test_gcloud(self) -> None:
        self.assert_runs_the_real("gcloud", sdk_binary("gcloud"), "--version")

    def test_bq_from_the_sdk_when_the_pane_has_none(self) -> None:
        path = f"{self.bin}:{self.system_dirs_without_the_sdk()}"
        self.assert_runs_the_real("bq", passwd_home_sdk("bq"), "version", path=path)

    def test_gcloud_from_the_sdk_when_the_pane_has_none(self) -> None:
        path = f"{self.bin}:{self.system_dirs_without_the_sdk()}"
        self.assert_runs_the_real("gcloud", passwd_home_sdk("gcloud"), "--version", path=path)

    def test_tmux_past_a_path_with_no_tmux_on_it(self) -> None:
        bash_only = self.root / "bash-only"
        bash_only.mkdir()
        (bash_only / "bash").symlink_to("/bin/bash")
        self.assert_runs_the_real("tmux", mise_which("tmux"), "-V", path=f"{self.bin}:{bash_only}")

    def test_pyright_and_basedpyright(self) -> None:
        for shim in ("pyright", "basedpyright"):
            with self.subTest(shim=shim):
                code, line, stderr = self.first_line([shim, "--version"], self.pane(SHIMS / shim, shim))
                self.assertEqual(code, 0, stderr)
                self.assertRegex(line, r"^basedpyright \d")
                (self.bin / shim).unlink()

    def test_omp(self) -> None:
        # shims/omp hands the call to agent-session, which runs `mise install` of this checkout's whole mise.toml into
        # the shim's mise data dir when it finds no omp on PATH: on 2027-01-02 a run in a copy of main installed that
        # copy's knives and legion pins into ~/.mise. So the shim runs on a data dir of the case's own, which links only
        # this machine's install of the pinned omp and its mise; the case fails without that install.
        try:
            real = machine_install("github:sjawhar/oh-my-pi", "omp")
        except unittest.SkipTest as missing:
            self.fail(str(missing))
        data = self.root / "mise-data"
        link = data / "installs" / real.relative_to(PASSWD_HOME / ".mise" / "installs")
        link.parent.mkdir(parents=True)
        link.symlink_to(real)
        (data / "shims").mkdir()
        (data / "shims" / "mise").symlink_to(machine_mise())
        release = f"omp/{pinned_version('github:sjawhar/oh-my-pi')}"
        want = self.first_line([str(real), "--version"], {"HOME": str(self.home), "PATH": SYSTEM_PATH})
        got = self.first_line(["omp", "--version"],
                              self.pane(SHIMS / "omp", "omp", OMP_MEMORY_SCOPE="off", MISE_DATA_DIR=str(data)))
        self.assertEqual((want[:2], got[:2]), ((0, release), (0, release)), f"{want[2]}\n{got[2]}")

    def test_codex_is_resolved(self) -> None:
        mise_which("codex")
        result = self.launch(["codex", "--version"], cwd=self.root, env=self.pane(SHIMS / "claude", "codex"))
        self.assertNotIn("no codex on PATH past this shim", result.stderr)


def function_source(shim: str, name: str) -> str | None:
    text = (SHIMS / shim).read_text(encoding="utf-8")
    start = text.find(f"\n{name}() {{\n")
    if start < 0:
        return None
    return text[start + 1 : text.index("\n}\n", start) + 3]


class SharedFunctionCopies(unittest.TestCase):
    """shims/ has no sourced library, so these functions are copied into each shim that needs them
    and kept identical by hand, as agent_context is (test_shim_agent_context.py)."""

    HOLDERS = {
        "mise_paths": ("jj", "tmux", "gh", "knives", "az", "claude", "ctx", "pyright", "basedpyright", "secrets", "pulumi", "omp"),
        "is_mise_shim": ("jj", "tmux", "gh", "az", "claude", "secrets", "pulumi"),
        "mise_pinned": ("jj", "tmux", "gh"),
    }

    def test_every_copy_is_identical_and_held_where_listed(self) -> None:
        shims = sorted(p.name for p in SHIMS.iterdir() if p.is_file() and not p.is_symlink() and os.access(p, os.X_OK))
        for name, holders in self.HOLDERS.items():
            with self.subTest(function=name):
                copies = {shim: function_source(shim, name) for shim in shims}
                self.assertEqual(sorted(s for s, body in copies.items() if body is not None), sorted(holders))
                first = copies[holders[0]]
                for shim in holders[1:]:
                    self.assertEqual(copies[shim], first, f"shims/{shim}'s {name} has drifted")


if __name__ == "__main__":
    unittest.main()
