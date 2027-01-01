#!/usr/bin/env python3
"""installers/knives.sh stops when the statements it migrated cannot be pushed.

The tests also read the message the installer prints when `knives ledger migrate`
fails: a problem before migrate drops the statements, entries it could not send,
a problem after the drop, an error before its report, and a migrate that dies.

`knives ledger migrate` sends the ledger entries it wrote before it exits. So when
that push fails, migrate's own report and exit status say so, and the install stops.

Runs against the knives in KNIVES_BIN, else the pinned one mise resolves (never the
shims/knives wrapper), and is skipped when that knives has no `knives ledger`. Two more
tests pin the link to the registry's private part (repos.local.toml from the .secrets clone),
and one the copy of repos.toml the installer renders through scripts/knives-registry-render.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.tests.test_dotfiles_follow import OMP_WORKSPACES, RegistryCopy

DOTFILES = Path(__file__).resolve().parents[2]
INSTALLER = DOTFILES / "installers" / "knives.sh"
LIB = DOTFILES / "installers" / "lib.sh"
RENDER = DOTFILES / "scripts" / "knives-registry-render"
LEDGER_URL = "https://github.com/trajectory-labs-pbc/knives-ledger"
HOSTNAME = "installer-test"
MACHINE = f"{HOSTNAME}-{Path('/etc/machine-id').read_text(encoding='utf-8')[:8]}"

KNIVES_SHIM = r"""
if [ "${1:-}" = ledger ] && [ "${2:-}" = sweep ] && [ -n "${KNIVES_SHIM_SWEEP_DIES:-}" ]; then
    echo "thread 'main' panicked (test shim)" >&2
    exit 101
fi
if [ "${1:-}" = ledger ] && [ "${2:-}" = migrate ] && [ -n "${KNIVES_SHIM_MIGRATE_DIES:-}" ]; then
    echo "thread 'main' panicked (test shim)" >&2
    exit 101
fi
exec "$KNIVES_BIN" "$@"
"""


def write_executable(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/bash\nset -euo pipefail\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def real_knives() -> str:
    """The knives binary itself, never a wrapper. On an agent session's PATH `knives` is
    shims/knives, which finds its binary through PATH again; with the test's stub first on that
    PATH the stub execs the shim, the shim finds the stub, and its loop guard refuses the run. So
    resolve the pin the way the shim does, through mise, unless KNIVES_BIN names one."""
    if os.environ.get("KNIVES_BIN"):
        return os.environ["KNIVES_BIN"]
    mise = shutil.which("mise") or str(DOTFILES / "bin" / "mise")
    found = subprocess.run(
        [mise, "which", "-C", "/", "knives", "--tool", "github:sjawhar/knives"],
        capture_output=True, text=True, stdin=subprocess.DEVNULL, check=False,
    )
    return found.stdout.strip() if found.returncode == 0 else ""


class KnivesInstallerMigratedPush(RegistryCopy, unittest.TestCase):
    def setUp(self) -> None:
        knives = real_knives()
        has_ledger = bool(knives) and subprocess.run(
            [knives, "ledger", "--help"], capture_output=True, check=False
        ).returncode == 0
        if not has_ledger:
            self.skipTest("needs a knives with `knives ledger`; set KNIVES_BIN")
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.dotfiles = self.root / "dotfiles"
        self.home = self.root / "home"
        self.config = self.home / ".config" / "knives"
        self.remote = self.root / "ledger.git"
        stubs = self.root / "bin"
        for d in (self.dotfiles / "installers", self.dotfiles / "knives", self.dotfiles / "scripts", self.config, stubs):
            d.mkdir(parents=True)
        for source in (INSTALLER, LIB):
            (self.dotfiles / "installers" / source.name).write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        render = self.dotfiles / "scripts" / RENDER.name
        render.write_text(RENDER.read_text(encoding="utf-8"), encoding="utf-8")
        render.chmod(0o755)
        (self.dotfiles / "knives" / "repos.toml").write_text(
            '[repos.smoke]\nupstream = "https://github.com/sjawhar/legion-smoke"\n'
            'origin = "https://github.com/sjawhar/legion-smoke-installer-test"\n'
            'ledger = "trajectory-labs-pbc/knives-ledger"\n',
            encoding="utf-8",
        )
        with (self.dotfiles / "knives" / "repos.toml").open("a", encoding="utf-8") as registry:
            registry.write(
                '\n[repos.omp]\nupstream = "https://github.com/sjawhar/legion-smoke-omp"\n'
                'origin = "https://github.com/sjawhar/legion-smoke-omp-installer-test"\n'
                f"{OMP_WORKSPACES}\n"
            )
        (self.config / "state.json").write_text('{"tracked_pulls": {"smoke/feat/x": 544}}', encoding="utf-8")
        (self.home / ".gitconfig").write_text(f'[url "{self.remote}"]\n\tinsteadOf = {LEDGER_URL}\n', encoding="utf-8")
        subprocess.run(["git", "init", "-q", "--bare", str(self.remote)], check=True)
        write_executable(stubs / "hostname", f"echo {HOSTNAME}")
        write_executable(stubs / "knives", KNIVES_SHIM)
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{stubs}:/usr/local/bin:/usr/bin:/bin",
            "KNIVES_BIN": knives,
        }

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def render_script(self, home: Path | None = None) -> Path:
        """The render the installer ran: this case's dotfiles copy, not one under HOME."""
        return self.dotfiles / "scripts" / RENDER.name

    def refuse_pushes(self) -> None:
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_text('#!/bin/sh\necho "push refused by the test" >&2\nexit 1\n', encoding="utf-8")
        hook.chmod(0o755)

    def install(self) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(self.dotfiles / "installers" / "knives.sh")],
            capture_output=True, text=True, env=self.env, check=False,
        )

    def refs_on_remote(self) -> list[str]:
        out = subprocess.run(
            ["git", "--git-dir", str(self.remote), "for-each-ref", "--format=%(refname)", "refs/knives/"],
            capture_output=True, text=True, check=True,
        ).stdout
        return out.split()

    def statements_left(self) -> int:
        state = json.loads((self.config / "state.json").read_text(encoding="utf-8"))
        return len(state.get("tracked_pulls", {}))

    def test_a_refused_push_of_the_migrated_statements_stops_the_install(self) -> None:
        self.refuse_pushes()

        result = self.install()

        self.assert_migrate_failed(result, "did not reach the ledger")
        self.assertIn("`knives ledger sweep` sends them", result.stderr, result.stdout + result.stderr)
        self.assertEqual(self.statements_left(), 0, result.stdout + result.stderr)
        self.assertEqual(self.refs_on_remote(), [], result.stdout + result.stderr)

        result = self.install()

        self.assertNotEqual(
            result.returncode, 0,
            "the installer exited 0 though its migrated statement could not be pushed:\n"
            + result.stdout + result.stderr,
        )
        self.assertIn("unsent: 1", result.stderr, result.stdout + result.stderr)
        self.assertEqual(self.refs_on_remote(), [], result.stdout + result.stderr)

        (self.remote / "hooks" / "pre-receive").unlink()
        result = self.install()

        self.assert_install_succeeded(result)

    def test_control_an_accepted_push_carries_the_migrated_statements(self) -> None:
        result = self.install()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('"outcome":"swept"', result.stderr, result.stdout + result.stderr)
        self.assertEqual(self.statements_left(), 0, result.stdout + result.stderr)
        self.assertEqual(self.refs_on_remote(), [f"refs/knives/{MACHINE}"], result.stdout + result.stderr)

    def test_a_new_machine_that_cannot_reach_the_ledger_yet_still_installs(self) -> None:
        (self.config / "state.json").unlink()
        (self.home / ".gitconfig").write_text(
            f'[url "{self.root / "unreachable.git"}"]\n\tinsteadOf = {LEDGER_URL}\n', encoding="utf-8"
        )

        result = self.install()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('"unsent":0', result.stderr.replace(" ", ""), result.stdout + result.stderr)
        self.assertIn("gh auth login", result.stderr)
        self.assertTrue((self.config / "ledger-repositories" / "trajectory-labs-pbc--knives-ledger.git").is_dir())

    def test_a_sweep_that_dies_without_output_stops_the_install(self) -> None:
        (self.config / "state.json").unlink()
        self.env["KNIVES_SHIM_SWEEP_DIES"] = "1"

        result = self.install()

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("unsent: -1", result.stderr)

    def assert_migrate_failed(self, result: subprocess.CompletedProcess[str], knives_text: str) -> None:
        """The installer stopped with migrate's status 3, and its message is the last three lines
        of stderr. A line that knives printed before the message holds knives_text."""
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        rerun = subprocess.run(
            ["bash", "-c", 'printf "bash %q" "$1"', "_", str(self.dotfiles / "installers" / "knives.sh")],
            capture_output=True, text=True, env=self.env, check=True,
        ).stdout
        lines = result.stderr.splitlines()
        self.maxDiff = None
        self.assertEqual(
            lines[-3:],
            [
                "knives: `knives ledger migrate` exited 3.",
                "knives: the lines it printed above say what went wrong. Fix each problem they name"
                f" that needs a fix, then run: {rerun}",
                f"knives: if a line above asks for a change to repos.toml, make it in {self.dotfiles}/knives/repos.toml:"
                " at each run this installer replaces ~/.config/knives/repos.toml with a render of that file.",
            ],
            result.stdout + result.stderr,
        )
        self.assertTrue(
            any(knives_text in line for line in lines[:-3]),
            f"no line before the installer's message holds {knives_text!r}:\n" + result.stdout + result.stderr,
        )

    def assert_install_succeeded(self, result: subprocess.CompletedProcess[str]) -> None:
        """The installer exited 0, state.json holds no statement, and the remote holds this machine's ref."""
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.statements_left(), 0, result.stdout + result.stderr)
        self.assertEqual(self.refs_on_remote(), [f"refs/knives/{MACHINE}"], result.stdout + result.stderr)

    def test_a_mac_with_no_knives_that_runs_joins_no_ledger_and_installs(self) -> None:
        """knives releases only a Linux binary, and mise.toml pins it to Linux alone: on a Mac without a knives of its
        own, `knives` is shims/knives, which exits 127. The installer says so and skips the ledger steps. On Linux the
        same failure still stops the install, and a Mac with a knives that runs joins the ledger as Linux does."""
        runs = dict(self.env)
        self.env = {**runs, "KNIVES_BIN": str(self.root / "no-knives-here"), "OSTYPE": "darwin23"}
        with self.subTest(case="macOS with no knives that runs"):
            result = self.install()
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("does not join the knives ledger", result.stderr)
            self.assertFalse((self.config / "ledger-repositories").exists(), result.stdout + result.stderr)
            self.assertEqual(self.refs_on_remote(), [], result.stdout + result.stderr)
        del self.env["OSTYPE"]
        with self.subTest(case="Linux with no knives that runs"):
            result = self.install()
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertNotIn("does not join the knives ledger", result.stderr)
            self.assertEqual(self.refs_on_remote(), [], result.stdout + result.stderr)
        self.env = {**runs, "OSTYPE": "darwin23"}
        with self.subTest(case="macOS with a knives that runs"):
            self.assert_install_succeeded(self.install())

    def test_a_migrate_that_cannot_pull_the_ledger_keeps_the_statements_and_says_what_to_run(self) -> None:
        (self.home / ".gitconfig").write_text(
            f'[url "{self.root / "unreachable.git"}"]\n\tinsteadOf = {LEDGER_URL}\n', encoding="utf-8"
        )

        result = self.install()

        self.assert_migrate_failed(result, "could not be pulled")
        self.assertEqual(self.statements_left(), 1, result.stdout + result.stderr)
        self.assertEqual(self.refs_on_remote(), [], result.stdout + result.stderr)

        (self.home / ".gitconfig").write_text(f'[url "{self.remote}"]\n\tinsteadOf = {LEDGER_URL}\n', encoding="utf-8")
        result = self.install()

        self.assert_install_succeeded(result)

    def test_a_statement_of_a_fork_the_registry_lost_is_fixed_in_the_dotfiles_registry(self) -> None:
        (self.config / "state.json").write_text('{"tracked_pulls": {"gone/feat/x": 7}}', encoding="utf-8")

        result = self.install()

        self.assert_migrate_failed(result, "no fork in repos.toml is named gone")
        self.assertEqual(self.statements_left(), 1, result.stdout + result.stderr)
        self.assertEqual(self.refs_on_remote(), [], result.stdout + result.stderr)

        with (self.dotfiles / "knives" / "repos.toml").open("a", encoding="utf-8") as registry:
            registry.write(
                '\n[repos.gone]\nupstream = "https://github.com/sjawhar/legion-smoke-gone"\n'
                'origin = "https://github.com/sjawhar/legion-smoke-gone-installer-test"\n'
                f'ledger = "{LEDGER_URL.removeprefix("https://github.com/")}"\n'
            )
        result = self.install()

        self.assert_install_succeeded(result)

    def test_a_sightings_file_migrate_cannot_read_stops_the_install_after_the_drop(self) -> None:
        (self.config / "seen.json").write_text("not json", encoding="utf-8")

        result = self.install()

        self.assert_migrate_failed(result, "workspace sightings not renamed")
        self.assertEqual(self.statements_left(), 0, result.stdout + result.stderr)
        self.assertEqual(self.refs_on_remote(), [f"refs/knives/{MACHINE}"], result.stdout + result.stderr)

        (self.config / "seen.json").unlink()
        result = self.install()

        self.assert_install_succeeded(result)

    def test_a_statement_the_ledger_already_states_otherwise_needs_only_a_second_run(self) -> None:
        first = self.install()
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        (self.config / "state.json").write_text('{"tracked_pulls": {"smoke/feat/x": 545}}', encoding="utf-8")

        result = self.install()

        self.assert_migrate_failed(result, "but the ledger already states")
        self.assertEqual(self.statements_left(), 0, result.stdout + result.stderr)
        self.assertEqual(self.refs_on_remote(), [f"refs/knives/{MACHINE}"], result.stdout + result.stderr)

        result = self.install()

        self.assert_install_succeeded(result)

    def test_a_state_file_migrate_cannot_read_stops_the_install_before_its_report(self) -> None:
        state = self.config / "state.json"
        state.write_text("not json", encoding="utf-8")
        before = state.read_bytes()

        result = self.install()

        self.assert_migrate_failed(result, "is not valid state")
        self.assertEqual(state.read_bytes(), before, result.stdout + result.stderr)

        state.write_text('{"tracked_pulls": {"smoke/feat/x": 544}}', encoding="utf-8")
        result = self.install()

        self.assert_install_succeeded(result)

    def test_a_migrate_that_dies_without_output_stops_the_install_with_its_status(self) -> None:
        self.env["KNIVES_SHIM_MIGRATE_DIES"] = "1"

        result = self.install()

        self.assertEqual(result.returncode, 101, result.stdout + result.stderr)
        lines = result.stderr.splitlines()
        self.assertEqual(lines[-1], "knives: `knives ledger migrate` exited 101.", result.stdout + result.stderr)
        self.assertEqual(lines[-2], "thread 'main' panicked (test shim)", result.stdout + result.stderr)
        self.assertNotIn("the lines it printed above", result.stderr, result.stdout + result.stderr)
        self.assertEqual(self.statements_left(), 1, result.stdout + result.stderr)

    def test_the_command_the_message_names_runs_from_a_dotfiles_path_with_a_space(self) -> None:
        spaced = self.root / "dot files"
        self.dotfiles.rename(spaced)
        self.dotfiles = spaced
        (self.home / ".gitconfig").write_text(
            f'[url "{self.root / "unreachable.git"}"]\n\tinsteadOf = {LEDGER_URL}\n', encoding="utf-8"
        )

        result = self.install()

        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        named = [line.split("then run: ", 1)[1] for line in result.stderr.splitlines() if "then run: " in line]
        self.assertEqual(len(named), 1, result.stdout + result.stderr)

        (self.home / ".gitconfig").write_text(f'[url "{self.remote}"]\n\tinsteadOf = {LEDGER_URL}\n', encoding="utf-8")
        rerun = subprocess.run(["bash", "-c", named[0]], capture_output=True, text=True, env=self.env, check=False)

        self.assert_install_succeeded(rerun)

    def ledger_git_dir(self) -> Path:
        """The git directory the installer makes for the ledger, `<owner>--<name>.git`."""
        ledger = LEDGER_URL.removeprefix("https://github.com/")
        return self.config / "ledger-repositories" / f"{ledger.replace('/', '--')}.git"

    def test_a_git_directory_that_knives_makes_during_the_install_is_kept(self) -> None:
        real_git = shutil.which("git", path="/usr/local/bin:/usr/bin:/bin")
        self.assertIsNotNone(real_git, "needs git in /usr/local/bin, /usr/bin or /bin")
        git_dir = self.ledger_git_dir()
        joined = f"{HOSTNAME}-0000feed"
        write_executable(
            self.root / "bin" / "git",
            'if [ "$#" -eq 4 ] && [ "$1 $2 $3" = "init --quiet --bare" ]'
            f' && [ ! -e "{git_dir}" ]; then\n'
            f'    scratch="$(mktemp -d "{self.config}/.knives-joining-XXXXXX")"\n'
            '    made="$scratch/ledger.git"\n'
            f'    "{real_git}" init --quiet --bare "$made"\n'
            f'    "{real_git}" --git-dir="$made" config core.bare false\n'
            f'    "{real_git}" --git-dir="$made" config core.worktree "{self.config / "ledger"}"\n'
            f'    "{real_git}" --git-dir="$made" remote add origin "{LEDGER_URL}"\n'
            f'    "{real_git}" --git-dir="$made" config knives.machine "{joined}"\n'
            f'    mv "$made" "{git_dir}"\n'
            '    rmdir "$scratch"\n'
            'fi\n'
            f'exec "{real_git}" "$@"',
        )

        (self.config / "state.json").unlink()

        result = self.install()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

        def config(*key: str) -> list[str]:
            return subprocess.run(
                ["git", "--git-dir", str(git_dir), "config", *key],
                capture_output=True, text=True, env=self.env, check=False,
            ).stdout.split()

        self.assertEqual(config("--get-all", "remote.origin.url"), [LEDGER_URL], result.stdout + result.stderr)
        self.assertEqual(config("knives.machine"), [joined], result.stdout + result.stderr)
        self.assertEqual(config("core.bare"), ["false"], result.stdout + result.stderr)
        self.assertEqual(
            sorted(p.name for p in self.config.glob(".knives-installer-joining-*")), [],
            result.stdout + result.stderr,
        )
        self.assertEqual(
            [p.name for p in git_dir.iterdir() if (p / "HEAD").is_file()], [],
            f"the installer moved its git directory into {git_dir}:\n" + result.stdout + result.stderr,
        )

    def test_a_knives_command_never_finds_the_ledger_git_directory_half_made(self) -> None:
        real_git = shutil.which("git", path="/usr/local/bin:/usr/bin:/bin")
        self.assertIsNotNone(real_git, "needs git in /usr/local/bin, /usr/bin or /bin")
        git_dir = self.ledger_git_dir()
        log = self.root / "half-made.log"
        write_executable(
            self.root / "bin" / "git",
            f'if [ -e "{git_dir}" ]; then\n'
            f'    origin="$("{real_git}" --git-dir="{git_dir}" config remote.origin.url || true)"\n'
            f'    machine="$("{real_git}" --git-dir="{git_dir}" config knives.machine || true)"\n'
            f'    bare="$("{real_git}" --git-dir="{git_dir}" config core.bare || true)"\n'
            '    if [ -z "$origin" ] || [ -z "$machine" ] || [ "$bare" != false ]; then\n'
            f'        echo "before git $*: origin=$origin machine=$machine bare=$bare" >>"{log}"\n'
            '    fi\n'
            'fi\n'
            f'exec "{real_git}" "$@"',
        )

        (self.config / "state.json").unlink()

        result = self.install()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        half_made = log.read_text(encoding="utf-8") if log.exists() else ""
        self.assertEqual(half_made, "", "the ledger's git directory stood there half made:\n" + half_made)
        origin = subprocess.run(
            [real_git, "--git-dir", str(git_dir), "config", "remote.origin.url"],
            capture_output=True, text=True, env=self.env, check=False,
        )
        self.assertEqual(origin.stdout.strip(), LEDGER_URL, result.stdout + result.stderr + origin.stderr)

    def ledger_config(self, *key: str) -> list[str]:
        """What `git config <key...>` prints for the ledger's git directory, one value per line."""
        return subprocess.run(
            ["git", "--git-dir", str(self.ledger_git_dir()), "config", *key],
            capture_output=True, text=True, env=self.env, check=False,
        ).stdout.splitlines()

    def test_a_git_directory_with_no_origin_is_repaired_in_place(self) -> None:
        git_dir = self.ledger_git_dir()
        kept = f"refs/knives/{HOSTNAME}-0000cafe"
        author = {
            "GIT_AUTHOR_NAME": HOSTNAME, "GIT_AUTHOR_EMAIL": f"{HOSTNAME}@example.com",
            "GIT_COMMITTER_NAME": HOSTNAME, "GIT_COMMITTER_EMAIL": f"{HOSTNAME}@example.com",
        }

        def git(*args: str) -> str:
            return subprocess.run(
                ["git", "--git-dir", str(git_dir), *args],
                input="", capture_output=True, text=True, env={**self.env, **author}, check=True,
            ).stdout.strip()

        (self.config / "state.json").unlink()
        git_dir.parent.mkdir(parents=True)
        subprocess.run(["git", "init", "--quiet", "--bare", str(git_dir)], check=True, env=self.env)
        commit = git("commit-tree", git("mktree"), "-m", "a commit that a person made by hand")
        git("update-ref", kept, commit)
        marker = git_dir / "installer-test-marker"
        marker.write_text("kept\n", encoding="utf-8")

        result = self.install()

        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertEqual(git("rev-parse", kept), commit, output)
        self.assertEqual(marker.read_text(encoding="utf-8"), "kept\n", output)
        self.assertEqual(self.ledger_config("--get-all", "remote.origin.url"), [LEDGER_URL], output)
        self.assertEqual(
            self.ledger_config("--get-all", "remote.origin.fetch"), ["+refs/heads/*:refs/remotes/origin/*"], output
        )
        self.assertEqual(self.ledger_config("core.bare"), ["false"], output)
        self.assertEqual(self.ledger_config("core.worktree"), [str(self.config / "ledger")], output)
        self.assertEqual(self.ledger_config("--get-all", "knives.machine"), [MACHINE], output)

    def test_a_git_directory_with_a_push_url_and_no_origin_is_repaired_in_place(self) -> None:
        git_dir = self.ledger_git_dir()
        fetch = "+refs/knives/*:refs/knives-remotes/origin/*"
        push_url = LEDGER_URL

        (self.config / "state.json").unlink()
        git_dir.parent.mkdir(parents=True)
        subprocess.run(["git", "init", "--quiet", "--bare", str(git_dir)], check=True, env=self.env)
        for key, value in (("remote.origin.fetch", fetch), ("remote.origin.pushurl", push_url)):
            subprocess.run(["git", "--git-dir", str(git_dir), "config", key, value], check=True, env=self.env)

        result = self.install()

        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertEqual(self.ledger_config("--get-all", "remote.origin.url"), [LEDGER_URL], output)
        self.assertEqual(self.ledger_config("--get-all", "remote.origin.fetch"), [fetch], output)
        self.assertEqual(self.ledger_config("--get-all", "remote.origin.pushurl"), [push_url], output)
        self.assertEqual(self.ledger_config("core.bare"), ["false"], output)
        self.assertEqual(self.ledger_config("--get-all", "knives.machine"), [MACHINE], output)

    def test_the_repair_of_a_git_directory_with_no_origin_writes_the_origin_last(self) -> None:
        real_git = shutil.which("git", path="/usr/local/bin:/usr/bin:/bin")
        self.assertIsNotNone(real_git, "needs git in /usr/local/bin, /usr/bin or /bin")
        git_dir = self.ledger_git_dir()
        log = self.root / "origin-first.log"

        (self.config / "state.json").unlink()
        git_dir.parent.mkdir(parents=True)
        subprocess.run([real_git, "init", "--quiet", "--bare", str(git_dir)], check=True, env=self.env)
        write_executable(
            self.root / "bin" / "git",
            f'origin="$("{real_git}" --git-dir="{git_dir}" config --local remote.origin.url || true)"\n'
            'if [ -n "$origin" ]; then\n'
            f'    bare="$("{real_git}" --git-dir="{git_dir}" config --local core.bare || true)"\n'
            f'    worktree="$("{real_git}" --git-dir="{git_dir}" config --local core.worktree || true)"\n'
            f'    machine="$("{real_git}" --git-dir="{git_dir}" config --local knives.machine || true)"\n'
            '    if [ "$bare" != false ] || [ -z "$worktree" ] || [ -z "$machine" ]; then\n'
            f'        echo "before git $*: bare=$bare worktree=$worktree machine=$machine" >>"{log}"\n'
            '    fi\n'
            'fi\n'
            f'exec "{real_git}" "$@"',
        )

        result = self.install()

        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        origin_first = log.read_text(encoding="utf-8") if log.exists() else ""
        self.assertEqual(origin_first, "", "the git directory had an origin before its other keys:\n" + origin_first)
        self.assertEqual(self.ledger_config("--get-all", "remote.origin.url"), [LEDGER_URL], output)

    def test_the_repair_of_a_git_directory_with_no_origin_keeps_its_work_tree(self) -> None:
        git_dir = self.ledger_git_dir()
        work_tree = self.root / "another-work-tree"

        (self.config / "state.json").unlink()
        git_dir.parent.mkdir(parents=True)
        work_tree.mkdir()
        for args in (
            ["init", "--quiet", "--bare", str(git_dir)],
            [f"--git-dir={git_dir}", "config", "core.bare", "false"],
            [f"--git-dir={git_dir}", "config", "core.worktree", str(work_tree)],
        ):
            subprocess.run(["git", *args], check=True, env=self.env)

        result = self.install()

        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertEqual(self.ledger_config("--get-all", "core.worktree"), [str(work_tree)], output)
        self.assertEqual(self.ledger_config("--get-all", "remote.origin.url"), [LEDGER_URL], output)

    def test_a_git_directory_with_an_origin_and_no_machine_name_gets_one(self) -> None:
        git_dir = self.ledger_git_dir()

        (self.config / "state.json").unlink()
        git_dir.parent.mkdir(parents=True)
        for args in (
            ["init", "--quiet", "--bare", str(git_dir)],
            [f"--git-dir={git_dir}", "config", "core.bare", "false"],
            [f"--git-dir={git_dir}", "config", "core.worktree", str(self.config / "ledger")],
            [f"--git-dir={git_dir}", "remote", "add", "origin", LEDGER_URL],
        ):
            subprocess.run(["git", *args], check=True, env=self.env)

        result = self.install()

        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertEqual(self.ledger_config("--get-all", "knives.machine"), [MACHINE], output)
        self.assertEqual(self.ledger_config("--get-all", "remote.origin.url"), [LEDGER_URL], output)
        self.assertEqual(self.ledger_config("core.bare"), ["false"], output)

    def test_two_spellings_of_one_ledger_make_one_git_directory(self) -> None:
        (self.config / "state.json").unlink()
        with (self.dotfiles / "knives" / "repos.toml").open("a", encoding="utf-8") as registry:
            registry.write(
                '\n[repos.other]\nupstream = "https://github.com/sjawhar/legion-smoke-other"\n'
                'origin = "https://github.com/sjawhar/legion-smoke-other-installer-test"\n'
                'ledger = "Trajectory-Labs-PBC/knives-ledger.git"\n'
            )

        result = self.install()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            sorted(p.name for p in (self.config / "ledger-repositories").iterdir()),
            ["trajectory-labs-pbc--knives-ledger.git"],
            result.stdout + result.stderr,
        )

    def private_registry(self) -> Path:
        return self.dotfiles / ".secrets" / "dotfiles" / "knives" / "repos.local.toml"

    def test_the_private_registry_is_linked_when_the_private_clone_holds_it(self) -> None:
        (self.config / "state.json").unlink()
        self.private_registry().parent.mkdir(parents=True)
        self.private_registry().write_text('[repos.smoke]\nforbidden = ["acme-corp"]\n', encoding="utf-8")

        result = self.install()

        link = self.config / "repos.local.toml"
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(link.is_symlink(), result.stdout + result.stderr)
        self.assertEqual(link.resolve(), self.private_registry().resolve())
        listed = subprocess.run(
            [self.env["KNIVES_BIN"], "repos", "--json"], capture_output=True, text=True,
            env=self.env, check=False,
        )
        self.assertNotIn("not a valid registry", listed.stderr)

    def test_no_private_registry_is_linked_without_the_private_clone(self) -> None:
        (self.config / "state.json").unlink()

        result = self.install()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.config / "repos.local.toml").is_symlink())
        self.assertFalse((self.config / "repos.local.toml").exists())

    def test_an_install_renders_the_registry_and_an_unchanged_source_rewrites_nothing(self) -> None:
        (self.config / "state.json").unlink()
        source = (self.dotfiles / "knives" / "repos.toml").read_text(encoding="utf-8")

        result = self.install()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.copy.is_symlink())
        self.assert_copy_renders(source)

        before = [self.identity(p) for p in (self.copy, self.render_record)]
        again = subprocess.run(
            [str(self.dotfiles / "scripts" / "knives-registry-render"), "--if-changed"],
            capture_output=True, text=True, env={**self.env, "DOTFILES_DIR": str(self.dotfiles)}, check=False,
        )

        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn("unchanged", again.stdout)
        self.assertEqual([self.identity(p) for p in (self.copy, self.render_record)], before)


if __name__ == "__main__":
    unittest.main()
