#!/usr/bin/env python3
"""Tests for dotfiles-follow: it fast-forwards a clean checkout and installs its tools, keeps the
KEPT_FILES copies, follows the private overlay, and refuses, changing nothing, on every other
change.

Each case builds a throwaway origin and a clone of it at $HOME/.dotfiles in a temp dir, with a
private overlay at $HOME/.dotfiles/.secrets that is a clone of a throwaway overlay origin, and
stand-in `mise`, `knives`, `bun` and `systemctl` on PATH (the pin check is the follower's own,
check_pins). A run's reports are what run_once returns (it writes them to its log too). A refusal
case prints the report and asserts that HEAD, the index and every file of the checkout are as
they were.
"""

import argparse
import fcntl
import hashlib
import http.server
import importlib.machinery
import importlib.util
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path

DOTFILES = Path(__file__).resolve().parents[2]

SCRIPT = DOTFILES / "scripts" / "dotfiles-follow"
LOADER = importlib.machinery.SourceFileLoader("dotfiles_follow", str(SCRIPT))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
assert SPEC is not None
FOLLOW = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(FOLLOW)

PIN = "3.2.2"
FAKE_MISE = """#!/bin/sh
# mise install: exits FAKE_MISE_RC; mise ls --missing: lists nothing.
echo "$*" >> "$FAKE_LOG"
case "$1" in
    install)
        if flock -n -E 75 "${MISE_DATA_DIR:-$HOME/.mise}/.dotfiles-install.lock" true; then
            lock=free
        else
            rc=$?
            case "$rc" in
                75) lock=held ;;
                *) lock=probe-error-$rc ;;
            esac
        fi
        echo "install $lock ${MISE_DATA_DIR:-$HOME/.mise}" >> "$FAKE_LOG"
        [ "${FAKE_MISE_RC:-0}" = 0 ] || echo "mise ERROR Failed to install github:sjawhar/knives@3.2.2: HTTP 403" >&2
        exit "${FAKE_MISE_RC:-0}"
        ;;
    ls) [ -z "${FAKE_MISE_MISSING:-}" ] || echo "$FAKE_MISE_MISSING"; exit 0 ;;
esac
exit 0
"""
FAKE_KNIVES = f"""#!/bin/sh
echo "knives {PIN}"
"""
FAKE_BUN = """#!/bin/sh
# bun install --frozen-lockfile: logs its directory and data directory, then exits FAKE_BUN_RC.
echo "bun $* in ${PWD##*/.dotfiles/} data=${MISE_DATA_DIR-unset}" >> "$FAKE_LOG"
[ "${FAKE_BUN_RC:-0}" = 0 ] || echo "error: lockfile had changes, but lockfile is frozen" >&2
exit "${FAKE_BUN_RC:-0}"
"""
FAKE_SYSTEMCTL = """#!/bin/sh
# systemctl: logs its arguments to FAKE_SYSTEMCTL_LOG, prints FAKE_SYSTEMCTL_OUT and exits FAKE_SYSTEMCTL_RC.
echo "systemctl $*" >> "$FAKE_SYSTEMCTL_LOG"
[ -z "${FAKE_SYSTEMCTL_OUT:-}" ] || echo "$FAKE_SYSTEMCTL_OUT" >&2
exit "${FAKE_SYSTEMCTL_RC:-0}"
"""
PLUGINS_V1 = '{\n  "dependencies": {\n    "@sjawhar/pi-envoy": "15.1.2"\n  }\n}\n'
PLUGINS_V2 = '{\n  "dependencies": {\n    "@sjawhar/pi-envoy": "15.5.0"\n  }\n}\n'
LOCK_V1 = '{ "@sjawhar/pi-envoy": ["@sjawhar/pi-envoy@15.1.2"] }\n'
LOCK_V2 = '{ "@sjawhar/pi-envoy": ["@sjawhar/pi-envoy@15.5.0"] }\n'


class Harness(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home = root / "home"
        self.home.mkdir()
        self.origin = root / "origin.git"
        self.upstream = root / "upstream"
        self.repo = self.home / ".dotfiles"
        self.state = root / "state.json"
        self.fake_log = root / "fake.log"
        fakebin = root / "bin"
        fakebin.mkdir()
        self.fakebin = fakebin
        self.systemctl_log = root / "systemctl.log"
        for name, body in (("mise", FAKE_MISE), ("knives", FAKE_KNIVES), ("bun", FAKE_BUN), ("systemctl", FAKE_SYSTEMCTL)):
            (fakebin / name).write_text(body)
            (fakebin / name).chmod(0o755)
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("GIT_", "ENVOY", "MISE_", "DOTFILES_", "XDG_CONFIG", "XDG_STATE"))
        }
        env.update(
            HOME=str(self.home),
            PATH=f"{fakebin}:{os.environ['PATH']}",
            XDG_CONFIG_HOME=str(root / "config"),
            FAKE_LOG=str(self.fake_log),
            FAKE_SYSTEMCTL_LOG=str(self.systemctl_log),
            FAKE_MISE_RC="0",
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=str(root / "gitconfig"),
            GIT_AUTHOR_NAME="t",
            GIT_AUTHOR_EMAIL="t@example.com",
            GIT_COMMITTER_NAME="t",
            GIT_COMMITTER_EMAIL="t@example.com",
        )
        (root / "gitconfig").write_text("[init]\n\tdefaultBranch = main\n[commit]\n\tgpgsign = false\n")
        self.env_patch = unittest.mock.patch.dict(os.environ, env, clear=True)
        self.env_patch.start()

        self.sh("git", "init", "-q", "--bare", str(self.origin))
        self.sh("git", "clone", "-q", str(self.origin), str(self.upstream))
        (self.upstream / "mise.toml").write_text(f'[tools]\n"github:sjawhar/knives" = "{PIN}"\n')
        (self.upstream / "secrets.env").write_text("COMMITTED=1\n")
        (self.upstream / "scripts").mkdir()
        (self.upstream / "scripts" / "tool").write_text("v1\n")
        linker = self.upstream / "scripts/omp-link-rules"
        linker.write_text("#!/bin/sh\nexit 0\n")
        linker.chmod(linker.stat().st_mode | stat.S_IEXEC)
        (self.upstream / ".gitignore").write_text(".secrets/\nomp/*.local.yml\nomp/plugins/node_modules/\n")
        (self.upstream / "omp" / "plugins").mkdir(parents=True)
        (self.upstream / "omp" / "plugins" / "package.json").write_text(PLUGINS_V1)
        (self.upstream / "omp" / "plugins" / "bun.lock").write_text(LOCK_V1)
        self.commit_upstream("initial")
        self.sh("git", "clone", "-q", str(self.origin), str(self.repo))
        (self.repo / "secrets.env").write_text("COMMITTED=1\nWORKING_COPY=1\n")
        (self.repo / "omp").mkdir(exist_ok=True)
        (self.repo / "omp" / "models.local.yml").write_text("providers: {}\n")
        self.overlay_origin = root / "overlay.git"
        self.overlay_upstream = root / "overlay-upstream"
        self.overlay = self.repo / ".secrets"
        self.sh("git", "init", "-q", "--bare", str(self.overlay_origin))
        self.sh("git", "clone", "-q", str(self.overlay_origin), str(self.overlay_upstream))
        self.overlay_tip = self.commit_overlay(
            "the overlay", **{"dotfiles/env.sh": "EXAMPLE_HOST=devbox\n", ".gitignore": "secrets.local.env\n"}
        )
        self.sh("git", "clone", "-q", str(self.overlay_origin), str(self.overlay))
        (self.overlay / "secrets.local.env").write_text("X=1\n")
        self.default_state_patch = unittest.mock.patch.object(FOLLOW, "DEFAULT_STATE", self.state)
        self.default_state_patch.start()

    def tearDown(self) -> None:
        self.default_state_patch.stop()
        self.env_patch.stop()
        self.tmp.cleanup()

    def sh(self, *argv: str, cwd: Path | None = None) -> str:
        return subprocess.run(
            argv, cwd=cwd, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit_upstream(self, message: str, **files: str) -> str:
        for name, body in files.items():
            path = self.upstream / name.replace("__", "/")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body)
        self.sh("git", "add", "-A", cwd=self.upstream)
        self.sh("git", "commit", "-q", "-m", message, cwd=self.upstream)
        self.sh("git", "push", "-q", "origin", "HEAD:main", cwd=self.upstream)
        return self.sh("git", "rev-parse", "HEAD", cwd=self.upstream)

    def commit_overlay(self, message: str, **files: str) -> str:
        """Commit FILES (named as commit_upstream names them) to the overlay's origin: its new tip."""
        for name, body in files.items():
            path = self.overlay_upstream / name.replace("__", "/")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body)
        self.sh("git", "add", "-A", cwd=self.overlay_upstream)
        self.sh("git", "commit", "-q", "-m", message, cwd=self.overlay_upstream)
        self.sh("git", "push", "-q", "origin", "HEAD:main", cwd=self.overlay_upstream)
        return self.sh("git", "rev-parse", "HEAD", cwd=self.overlay_upstream)

    def overlay_head(self) -> str:
        return self.sh("git", "rev-parse", "HEAD", cwd=self.overlay)

    def head(self) -> str:
        return self.sh("git", "rev-parse", "HEAD", cwd=self.repo)

    def snapshot(self) -> dict:
        """HEAD, the index, and every file's bytes: what a refusal must leave as it was."""
        files = {}
        for path in sorted(self.repo.rglob("*")):
            if ".git" in path.relative_to(self.repo).parts or not path.is_file():
                continue
            files[str(path.relative_to(self.repo))] = hashlib.sha256(path.read_bytes()).hexdigest()
        return {
            "HEAD": self.head(),
            "index": self.sh("git", "ls-files", "-s", cwd=self.repo),
            "status": self.sh("git", "status", "--porcelain=v1", "--untracked-files=all", cwd=self.repo),
            "files": files,
        }

    def options(self, **overrides) -> argparse.Namespace:
        values = {
            "repo": self.repo,
            "remote": "origin",
            "branch": "main",
            "state": self.state,
            "fetch_grace": 3,
            "fetch_timeout": 60.0,
            "mise_timeout": 60.0,
            "check_timeout": 60.0,
        }
        values.update(overrides)
        return argparse.Namespace(**values)

    def run_follow(self, now: float = 1_000_000.0, **overrides) -> list[str]:
        with unittest.mock.patch.object(FOLLOW.time, "time", lambda: now):
            return FOLLOW.run_once(self.options(**overrides))

    def logged_run(self, now: float, **overrides) -> list[str]:
        """The log lines of one run_follow that reports nothing."""
        with unittest.mock.patch.object(FOLLOW, "log", wraps=FOLLOW.log) as logged:
            self.assertEqual(self.run_follow(now=now, **overrides), [])
        return [call.args[0] for call in logged.call_args_list]

    def other_checkout(self, **files: str) -> Path:
        """A clone that is not ~/.dotfiles, at the main of an origin of its own, one commit ahead of
        ~/.dotfiles' origin: the commit of FILES (named as commit_upstream names them, a new file
        included; a new scripts/tool when none). A run in it leaves ~/.dotfiles where it is, and its
        HEAD is never ~/.dotfiles'."""
        root = Path(self.tmp.name)
        origin, other = root / "other-origin.git", root / "other"
        self.sh("git", "clone", "-q", "--bare", str(self.origin), str(origin))
        self.sh("git", "clone", "-q", str(origin), str(other))
        for name, body in (files or {"scripts/tool": "another checkout's tool\n"}).items():
            path = other / name.replace("__", "/")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body)
        self.sh("git", "add", "-A", cwd=other)
        self.sh("git", "commit", "-q", "-m", "another checkout's commit", cwd=other)
        self.sh("git", "push", "-q", "origin", "HEAD:main", cwd=other)
        return other

    def state_data(self) -> dict:
        import json

        return json.loads(self.state.read_text())

    def tools_passed(self) -> None:
        """A state whose tools step already passed at HEAD, with the overlay at its HEAD, so a run
        skips that step."""
        self.state.write_text(json.dumps({"tools_ok_head": self.head(), "tools_ok_overlay": self.overlay_head()}))

    def show(self, case: str, messages: list[str], before: dict, after: dict) -> None:
        print(f"\n===== {case}: {len(messages)} report(s) in the run's log", file=sys.stderr)
        for text in messages:
            print(text, file=sys.stderr)
            print("-----", file=sys.stderr)
        print(
            f"checkout before: HEAD {before['HEAD'][:12]}, status {before['status']!r}, {len(before['files'])} files\n"
            f"checkout after:  HEAD {after['HEAD'][:12]}, status {after['status']!r}, {len(after['files'])} files;"
            f" unchanged: {before == after}",
            file=sys.stderr,
        )

    def assert_refused(self, case: str, headline: str, contains: str) -> list[str]:
        before = self.snapshot()
        messages = self.run_follow()
        after = self.snapshot()
        self.show(case, messages, before, after)
        self.assertEqual(before, after, "a refusal changed the checkout")
        self.assertEqual(len(messages), 1)
        self.assertIn("DOTFILES NOT FOLLOWING MAIN", messages[0])
        self.assertIn(headline, messages[0])
        self.assertIn(contains, messages[0])
        self.assertIn("It changed nothing in the checkout", messages[0])
        self.assertNotEqual(self.state_data()["last_outcome"], "ok")
        self.assertNotIn("install", self.fake_log.read_text() if self.fake_log.exists() else "")
        self.assertEqual(self.run_follow(now=1_000_600.0), [])
        self.assertEqual(self.snapshot(), before)
        return messages


class InstallTools(Harness):
    def test_mise_install_holds_the_shared_data_lock(self) -> None:
        data = self.home / "mise-data"
        lock = data / ".dotfiles-install.lock"
        os.environ["MISE_DATA_DIR"] = str(data)

        self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")
        self.assertTrue(lock.is_file())
        records = [
            line for line in self.fake_log.read_text().splitlines() if line.startswith("install ")
        ]
        self.assertEqual(records, [f"install held {lock.parent}"])

    def test_relative_mise_data_directory_is_absolute_for_the_shared_lock(self) -> None:
        previous = Path.cwd()
        data = self.home / "rel-data"
        try:
            os.chdir(self.home)
            os.environ["MISE_DATA_DIR"] = "rel-data"
            self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")
        finally:
            os.chdir(previous)

        records = [
            line for line in self.fake_log.read_text().splitlines() if line.startswith("install ")
        ]
        self.assertEqual(records, [f"install held {data}"])

    def test_mise_install_gets_the_default_data_directory_when_none_is_set(self) -> None:
        self.assertNotIn("MISE_DATA_DIR", os.environ)
        fakebin = Path(self.tmp.name) / "bin"
        (fakebin / "mise").write_text('#!/bin/sh\necho "$* data=${MISE_DATA_DIR-unset}" >> "$FAKE_LOG"\n')

        self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")
        records = [line for line in self.fake_log.read_text().splitlines() if line.startswith("install ")]
        self.assertEqual(records, [f"install data={self.home / '.mise'}"])

    def write_recording_pin_check(self) -> None:
        """A `knives` that records the MISE_DATA_DIR the pin check (check_pins) gives it."""
        knives = self.fakebin / "knives"
        knives.write_text(f'#!/bin/sh\necho "check data=${{MISE_DATA_DIR-unset}}" >> "$FAKE_LOG"\necho "knives {PIN}"\n')
        knives.chmod(0o755)

    def assert_tools_use_data_directory(self, expected: Path) -> None:
        records = self.fake_log.read_text().splitlines()
        mise = next(record for record in records if record.startswith("install held "))
        bun = next(record for record in records if record.startswith("bun install --frozen-lockfile "))
        check = next(record for record in records if record.startswith("check data="))
        self.assertEqual(mise.rsplit(" ", 1)[1], str(expected))
        self.assertEqual(bun.rsplit("data=", 1)[1], mise.rsplit(" ", 1)[1])
        self.assertEqual(check.removeprefix("check data="), mise.rsplit(" ", 1)[1])

    def test_every_tools_command_gets_the_default_mise_data_directory(self) -> None:
        self.assertNotIn("MISE_DATA_DIR", os.environ)
        self.write_recording_pin_check()

        self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")

        self.assert_tools_use_data_directory(self.home / ".mise")

    def test_every_tools_command_gets_the_absolute_relative_mise_data_directory(self) -> None:
        previous = Path.cwd()
        data = self.home / "rel-data"
        self.write_recording_pin_check()
        try:
            os.chdir(self.home)
            os.environ["MISE_DATA_DIR"] = "rel-data"
            self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")
        finally:
            os.chdir(previous)

        self.assert_tools_use_data_directory(data)

    def test_mise_install_timeout_waiting_for_the_shared_data_lock(self) -> None:
        data = self.home / "mise-data"
        data.mkdir()
        lock = data / ".dotfiles-install.lock"
        os.environ["MISE_DATA_DIR"] = str(data)

        def watchdog(_signum, _frame) -> None:
            raise AssertionError("install_tools did not return within 15 seconds")

        with open(lock, "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            previous_handler = signal.signal(signal.SIGALRM, watchdog)
            signal.alarm(15)
            try:
                why = FOLLOW.install_tools(self.repo, self.options(mise_timeout=2))
            finally:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, previous_handler)

        self.assertEqual(
            why,
            f"`mise install` in {FOLLOW.display_path(self.repo)} did not start: another install held "
            f"{FOLLOW.display_path(lock)} for 2 s",
        )
        self.assertFalse(self.fake_log.exists(), "mise install ran while another process held its lock")

    def test_an_unusable_mise_data_directory_is_a_tools_condition_not_a_crash(self) -> None:
        data = self.home / "mise-data"
        data.write_text("a file where the directory should be\n")
        os.environ["MISE_DATA_DIR"] = str(data)

        why = FOLLOW.install_tools(self.repo, self.options())

        self.assertTrue(
            why.startswith(f"`mise install` in {FOLLOW.display_path(self.repo)} did not start: cannot open "),
            why,
        )
        self.assertFalse(self.fake_log.exists(), "mise install ran without its lock")

    def bashrc_log(self, bashrc: str, timeout: float) -> list[str]:
        """What bashrc_mise_cache_dir logs for a checkout whose .bashrc is BASHRC."""
        (self.repo / ".bashrc").write_text(bashrc)
        with unittest.mock.patch.object(FOLLOW, "log") as logged:
            self.assertEqual(FOLLOW.bashrc_mise_cache_dir(self.repo, timeout), "")
        return [call.args[0] for call in logged.call_args_list]

    def test_a_bashrc_that_exits_124_is_not_reported_as_a_timeout(self) -> None:
        bashrc = FOLLOW.display_path(self.repo / ".bashrc")
        self.assertEqual(
            self.bashrc_log("exit 124\n", 30),
            [f"tools: `bash` sourcing {bashrc} exited 124, so the tools commands get no MISE_CACHE_DIR from it"],
        )

    def test_a_bashrc_that_takes_longer_than_the_timeout_is_reported_as_one(self) -> None:
        bashrc = FOLLOW.display_path(self.repo / ".bashrc")
        self.assertEqual(
            self.bashrc_log("sleep 30\n", 1),
            [f"tools: `bash` sourcing {bashrc} took longer than 1 s, so the tools commands get no MISE_CACHE_DIR from it"],
        )


RECORDING_LINKER = """#!/bin/sh
echo "link $DOTFILES_DIR" >> "$FAKE_LOG"
[ "${FAKE_LINK_RC:-0}" = 0 ] || echo "omp-link-rules: ~/.omp/agent/rules/new-rule.md is a file that differs" >&2
exit "${FAKE_LINK_RC:-0}"
"""
TOOLS_PASSED = (
    "tools: daemon-reload, mise install, frozen Bun install, marketplace pins, Claude Code plugins,"
    " the pin check and the overlay's installer passed"
)
RULES_LINKED = "rules: omp/rules/*.md, and the overlay's, linked into ~/.omp/agent/rules/"


def tools_passed_in(other: Path) -> str:
    """What install_tools logs in OTHER, a checkout that is not ~/.dotfiles, once mise, Bun and the
    pin check passed: it names only what ran, and the steps it skipped there."""
    return (
        "tools: mise install, frozen Bun install and the pin check passed; daemon-reload, rules,"
        " marketplace plugins, Claude Code plugins and the overlay's installer skipped:"
        f" {other} is not ~/.dotfiles"
    )


class RuleLinks(Harness):
    """Only ~/.dotfiles links omp/rules/*.md into ~/.omp/agent/rules/, as dotfiles-sync's tools
    step does (review 19, rule A): git mode follows any --repo, and a link made from another
    checkout would point every session's rules at it. The cases' state file is ~/.dotfiles's
    (Harness), so a run of another checkout here records nothing (rule B): its tools step, which
    links nothing, clears no condition there and stops no ~/.dotfiles retry."""

    def setUp(self) -> None:
        super().setUp()
        self.new = self.commit_upstream("a linker that records its runs", **{"scripts/omp-link-rules": RECORDING_LINKER})

    def links(self) -> list[str]:
        """The checkouts the linker ran for, in order."""
        lines = self.fake_log.read_text().splitlines() if self.fake_log.exists() else []
        return [line.removeprefix("link ") for line in lines if line.startswith("link ")]

    def test_only_home_dotfiles_links_the_omp_rules(self) -> None:
        other = self.other_checkout()
        with self.subTest(checkout="another clone"):
            lines = self.logged_run(1_000_000.0, repo=other)
            self.assertEqual(self.links(), [])
            self.assertIn(f"rules: {other} is not ~/.dotfiles; omp rules not linked", lines)
            self.assertNotIn(RULES_LINKED, lines)
            self.assertIn(tools_passed_in(other), lines)
            self.assertNotIn(TOOLS_PASSED, lines)
        with self.subTest(checkout="~/.dotfiles"):
            before = len(self.links())
            lines = self.logged_run(1_000_600.0)
            self.assertEqual(self.head(), self.new)
            self.assertEqual(self.links()[before:], [str(self.repo)])
            self.assertIn(RULES_LINKED, lines)
            self.assertFalse([line for line in lines if "omp rules not linked" in line], lines)
            self.assertIn(TOOLS_PASSED, lines)

    def test_another_checkout_leaves_an_open_tools_condition_open(self) -> None:
        def at_home_head() -> Path:
            clone = Path(self.tmp.name) / "clone"
            self.sh("git", "clone", "-q", str(self.origin), str(clone))
            return clone

        rows = (("~/.dotfiles' HEAD", at_home_head, True), ("a HEAD of its own", self.other_checkout, False))
        for k, (at, make, same_head) in enumerate(rows):
            with self.subTest(other_checkout_at=at):
                now = 1_000_000.0 + 1800 * k
                self.state.unlink(missing_ok=True)
                os.environ["FAKE_LINK_RC"] = "1"
                opened = self.run_follow(now=now)
                self.assertEqual(self.head(), self.new)
                self.assertEqual(len(opened), 1, opened)
                self.assertIn("TOOLS NOT INSTALLED: `scripts/omp-link-rules` in ~/.dotfiles exited 1:", opened[0])
                incident = self.state_data()["incidents"]["tools"]
                other = make()
                self.assertEqual(self.sh("git", "rev-parse", "HEAD", cwd=other) == self.new, same_head)
                lines = self.logged_run(now + 600, repo=other)
                self.assertIn(f"rules: {other} is not ~/.dotfiles; omp rules not linked", lines)
                self.assertIn(tools_passed_in(other), lines)
                self.assertEqual(self.state_data()["incidents"].get("tools"), incident)
                os.environ["FAKE_LINK_RC"] = "0"
                before = len(self.links())
                cleared = self.run_follow(now=now + 1200)
                self.assertEqual(self.links()[before:], [str(self.repo)])
                self.assertEqual(len(cleared), 1, cleared)
                self.assertIn("TOOLS NOT INSTALLED cleared", cleared[0])
                self.assertNotIn("tools", self.state_data()["incidents"])


class Follows(Harness):
    def test_the_kept_files_are_kept_files_git_tracks_in_home_dotfiles_only(self) -> None:
        kept, note = FOLLOW.kept_paths(self.repo)
        self.assertEqual((kept, note), ({"secrets.env"}, ""))
        self.assertEqual(FOLLOW.KEPT_FILES, ("secrets.env",))
        other = self.other_checkout()
        self.assertEqual(FOLLOW.kept_paths(other), (set(), ""))
        self.sh("git", "rm", "-q", "-f", "secrets.env", cwd=self.repo)
        self.sh("git", "commit", "-q", "-m", "no secrets.env", cwd=self.repo)
        self.assertEqual(FOLLOW.kept_paths(self.repo)[0], set())

    def test_a_modified_kept_file_fast_forwards_past_a_change_that_leaves_it_alone(self) -> None:
        self.assertEqual(self.sh("git", "status", "--porcelain", "--", "secrets.env", cwd=self.repo), "M secrets.env")
        new = self.commit_upstream("change a tool", scripts__tool="v2\n")
        self.assertEqual(self.run_follow(), [])
        self.assertEqual(self.head(), new)
        self.assertEqual((self.repo / "secrets.env").read_text(), "COMMITTED=1\nWORKING_COPY=1\n")
        self.assertEqual(self.state_data()["incidents"], {})

    def test_fast_forwards_keeps_the_secrets_copy_and_installs_tools(self) -> None:
        new = self.commit_upstream("change a tool", scripts__tool="v2\n")
        messages = self.run_follow()
        self.assertEqual(messages, [])
        self.assertEqual(self.head(), new)
        self.assertEqual((self.repo / "scripts/tool").read_text(), "v2\n")
        self.assertEqual((self.repo / "secrets.env").read_text(), "COMMITTED=1\nWORKING_COPY=1\n")
        log = self.fake_log.read_text().split("\n")
        self.assertIn("install", log)
        self.assertIn("ls --missing", log)
        data = self.state_data()
        self.assertEqual(data["last_outcome"], "ok")
        self.assertEqual(data["tools_ok_head"], new)
        self.assertEqual(self.run_follow(now=1_000_600.0), [])
        self.assertEqual(self.fake_log.read_text().split("\n").count("install"), 1)

    def test_a_hooks_incident_an_older_version_wrote_is_dropped(self) -> None:
        self.state.write_text(json.dumps({"incidents": {"hooks": {"opened_at": 1.0, "why": "open"}}}))
        with (
            unittest.mock.patch.object(sys, "argv", ["dotfiles-follow", "--state", str(self.state)]),
            unittest.mock.patch.object(FOLLOW.time, "time", lambda: 1_000_000.0),
        ):
            self.assertEqual(FOLLOW.main(), 0)
        data = self.state_data()
        self.assertEqual((data["incidents"], data["last_outcome"]), ({}, "ok"))


class Refuses(Harness):
    def test_uncommitted_change(self) -> None:
        self.commit_upstream("change a tool", scripts__tool="v2\n")
        (self.repo / "scripts/tool").write_text("edited here\n")
        messages = self.assert_refused("uncommitted change", "UNCOMMITTED CHANGES", " M scripts/tool")
        self.assertIn("Kept on purpose and not judged: secrets.env", messages[0])
        self.assertEqual(self.run_follow(now=1_000_000.0 + 7200), [])
        (self.repo / "scripts/tool").write_text("v1\n")
        cleared = self.run_follow(now=1_000_000.0 + 8400)
        self.assertEqual(len(cleared), 1)
        self.assertIn("DOTFILES FOLLOWING MAIN AGAIN", cleared[0])
        self.assertIn("UNCOMMITTED CHANGES cleared", cleared[0])
        self.assertEqual((self.repo / "scripts/tool").read_text(), "v2\n")

    def test_staged_change(self) -> None:
        self.commit_upstream("change a tool", scripts__tool="v2\n")
        (self.repo / "new-file").write_text("x\n")
        self.sh("git", "add", "new-file", cwd=self.repo)
        self.assert_refused("staged new file", "UNCOMMITTED CHANGES", "A  new-file")

    def test_untracked_file(self) -> None:
        self.commit_upstream("change a tool", scripts__tool="v2\n")
        (self.repo / "scripts" / "stray").write_text("x\n")
        self.assert_refused("untracked file", "UNCOMMITTED CHANGES", "?? scripts/stray")

    def test_git_status_failure_stops_follow(self) -> None:
        self.commit_upstream("change a tool", scripts__tool="v2\n")
        before = self.snapshot()
        git = FOLLOW.git

        def fail_status(repo, *args, **kwargs):
            if args[:1] == ("status",):
                return subprocess.CompletedProcess([], 1, "", "test git status failed")
            return git(repo, *args, **kwargs)

        with unittest.mock.patch.object(FOLLOW, "git", side_effect=fail_status):
            messages = self.run_follow()

        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(messages), 1)
        self.assertIn("UNCOMMITTED CHANGES", messages[0])
        self.assertIn("git status failed: test git status failed", messages[0])
        self.assertNotIn("install", self.fake_log.read_text() if self.fake_log.exists() else "")

    def test_deleted_kept_file(self) -> None:
        self.commit_upstream("change a tool", scripts__tool="v2\n")
        (self.repo / "secrets.env").unlink()
        self.assert_refused("kept file deleted", "UNCOMMITTED CHANGES", " D secrets.env")

    def test_non_fast_forward(self) -> None:
        self.commit_upstream("change a tool", scripts__tool="v2\n")
        (self.repo / "local").write_text("x\n")
        self.sh("git", "add", "local", cwd=self.repo)
        self.sh("git", "commit", "-q", "-m", "unpublished commit here", cwd=self.repo)
        self.assert_refused("non-fast-forward", "NOT A FAST-FORWARD", "unpublished commit here")

    def test_main_changes_the_kept_file(self) -> None:
        self.commit_upstream("rotate a key", **{"secrets.env": "COMMITTED=2\n"})
        self.assert_refused("merge touching secrets.env", "MAIN CHANGES A KEPT FILE", "changes secrets.env")
        merged = subprocess.run(
            ["git", "-C", str(self.repo), "merge", "--ff-only", "--dry-run", "origin/main"],
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(merged.returncode, 0)
        self.assertEqual((self.repo / "secrets.env").read_text(), "COMMITTED=1\nWORKING_COPY=1\n")

    def test_mise_install_failure(self) -> None:
        new = self.commit_upstream("pin a new knives", **{"mise.toml": f'[tools]\n"github:sjawhar/knives" = "{PIN}"\n# new\n'})
        os.environ["FAKE_MISE_RC"] = "1"
        before = self.snapshot()
        messages = self.run_follow()
        after = self.snapshot()
        self.show("mise install failure", messages, before, after)
        self.assertEqual(self.head(), new, "the fast-forward itself succeeded")
        changed = {name for name in before["files"].keys() | after["files"].keys() if before["files"].get(name) != after["files"].get(name)}
        self.assertEqual(changed, {"mise.toml"})
        self.assertEqual(len(messages), 1)
        self.assertIn("is on main, but a post-update step failed", messages[0].splitlines()[0])
        self.assertNotIn("NOT FOLLOWING MAIN", messages[0].splitlines()[0])
        self.assertIn(f"It fast-forwarded the checkout to {new[:12]} and changed nothing else", messages[0])
        self.assertIn("TOOLS NOT INSTALLED", messages[0])
        self.assertIn("`mise install`", messages[0])
        self.assertIn("HTTP 403", messages[0])
        self.assertEqual(self.state_data()["last_outcome"], "tools")
        self.assertEqual(self.run_follow(now=1_000_600.0), [])
        self.assertEqual(self.fake_log.read_text().split("\n").count("install"), 2)
        os.environ["FAKE_MISE_RC"] = "0"
        cleared = self.run_follow(now=1_001_200.0)
        self.assertEqual(len(cleared), 1)
        self.assertIn("TOOLS NOT INSTALLED cleared", cleared[0])
        self.assertEqual(self.state_data()["last_outcome"], "ok")

    def test_pin_check_failure(self) -> None:
        self.commit_upstream("pin a newer knives", **{"mise.toml": '[tools]\n"github:sjawhar/knives" = "9.9.9"\n'})
        messages = self.run_follow()
        self.assertEqual(len(messages), 1)
        self.assertIn("is on main, but a post-update step failed", messages[0].splitlines()[0])
        self.assertNotIn("NOT FOLLOWING MAIN", messages[0].splitlines()[0])
        self.assertIn("TOOLS NOT INSTALLED", messages[0])
        self.assertIn("FAIL knives: want 'knives 9.9.9', got: knives 3.2.2", messages[0])

    def test_fetch_failure_waits_for_grace(self) -> None:
        self.sh("git", "remote", "set-url", "origin", str(self.home / "missing.git"), cwd=self.repo)
        self.assertEqual(self.run_follow(now=1_000_000.0), [])
        self.assertEqual(self.run_follow(now=1_000_600.0), [])
        messages = self.run_follow(now=1_001_200.0)
        self.assertEqual(len(messages), 1)
        self.assertIn("CANNOT FETCH origin/main", messages[0])


class PinCheck(Harness):
    """The pin check (check_pins) in place of the old box check's pin mode: the installed knives is
    the mise.toml pin, and `mise ls --missing` lists nothing."""

    def test_passes_with_the_pinned_knives_and_nothing_missing(self) -> None:
        self.assertEqual(
            FOLLOW.check_pins(self.repo, 30, {}),
            (True, [f"ok   knives: knives {PIN} (the mise.toml pin)", "ok   mise: every pin in mise.toml is installed"]),
        )
        with unittest.mock.patch.object(FOLLOW, "log", wraps=FOLLOW.log) as logged:
            self.assertEqual(FOLLOW.install_tools(self.repo, self.options()), "")
        lines = [call.args[0] for call in logged.call_args_list]
        self.assertIn(f"  ok   knives: knives {PIN} (the mise.toml pin)", lines)
        self.assertIn("  ok   mise: every pin in mise.toml is installed", lines)

    def test_a_missing_mise_pin_fails_the_tools_step(self) -> None:
        os.environ["FAKE_MISE_MISSING"] = "node 22.0.0 (missing)\npython 3.13.1 (missing)"
        why = FOLLOW.install_tools(self.repo, self.options())
        self.assertTrue(why.startswith("`mise install` and the plugin installs passed, but the pin check failed:"), why)
        self.assertIn("FAIL mise ls --missing: node 22.0.0 (missing);python 3.13.1 (missing)", why)
        self.assertIn(f"ok   knives: knives {PIN} (the mise.toml pin)", why)

    def test_a_knives_that_cannot_start_fails_the_check(self) -> None:
        (self.fakebin / "knives").unlink()
        with unittest.mock.patch.dict(os.environ, {"PATH": f"{self.fakebin}:/usr/bin:/bin"}):
            passed, lines = FOLLOW.check_pins(self.repo, 30, {})
        self.assertFalse(passed)
        self.assertTrue(lines[0].startswith(f"FAIL knives: want 'knives {PIN}', got: "), lines)

    def test_a_mise_that_fails_silently_fails_the_check(self) -> None:
        """`mise ls --missing` that exits 1 and prints nothing is a failure, not "nothing missing"."""
        mise = self.fakebin / "mise"
        mise.write_text('#!/bin/sh\n[ "$1" = ls ] && exit 1\nexit 0\n')
        mise.chmod(0o755)
        passed, lines = FOLLOW.check_pins(self.repo, 30, {})
        self.assertFalse(passed)
        self.assertEqual(lines[1], "FAIL mise ls --missing exited 1: ")


class OverlayFollow(Harness):
    """Step 0: the private overlay, ~/.dotfiles/.secrets, follows its upstream by fast-forward
    before the checkout does. One that is present but cannot reach its upstream's tip, and a
    missing one, are a condition and hold nothing: the checkout follows main as with no overlay."""

    def test_a_clean_overlay_behind_its_upstream_fast_forwards_then_the_checkout(self) -> None:
        tip = self.commit_overlay("a new value", **{"dotfiles/env.sh": "EXAMPLE_HOST=devbox2\n"})
        new = self.commit_upstream("change a tool", scripts__tool="v2\n")
        lines = self.logged_run(1_000_000.0)
        self.assertEqual((self.overlay_head(), self.head()), (tip, new))
        self.assertEqual((self.overlay / "dotfiles/env.sh").read_text(), "EXAMPLE_HOST=devbox2\n")
        self.assertEqual((self.overlay / "secrets.local.env").read_text(), "X=1\n", "an ignored file is no change")
        self.assertTrue([line for line in lines if line.startswith("fast-forwarded the private overlay ")], lines)
        self.assertTrue([line for line in lines if "; overlay: fast-forwarded;" in line], lines)
        self.assertEqual(self.state_data()["incidents"], {})

    def test_a_dirty_overlay_behind_its_upstream_is_reported_and_the_checkout_still_moves(self) -> None:
        old_overlay = self.overlay_head()
        tip = self.commit_overlay("a new value", **{"dotfiles/env.sh": "EXAMPLE_HOST=devbox2\n"})
        new = self.commit_upstream("change a tool", scripts__tool="v2\n")
        (self.overlay / "dotfiles/env.sh").write_text("EXAMPLE_HOST=edited-here\n")
        messages = self.run_follow()
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("is on main, but its private overlay is not followed", messages[0].splitlines()[0])
        self.assertIn("PRIVATE OVERLAY NOT FOLLOWED: ", messages[0])
        self.assertIn(" M dotfiles/env.sh", messages[0])
        self.assertIn("The overlay stays at its HEAD; ~/.dotfiles still follows main.", messages[0])
        self.assertEqual((self.head(), self.overlay_head()), (new, old_overlay))
        self.assertEqual((self.overlay / "dotfiles/env.sh").read_text(), "EXAMPLE_HOST=edited-here\n")
        self.assertEqual((self.repo / "scripts/tool").read_text(), "v2\n")
        self.assertEqual(self.run_follow(now=1_000_600.0), [])
        self.sh("git", "checkout", "--", "dotfiles/env.sh", cwd=self.overlay)
        cleared = self.run_follow(now=1_001_200.0)
        self.assertEqual(len(cleared), 1, cleared)
        self.assertIn("PRIVATE OVERLAY NOT FOLLOWED cleared", cleared[0])
        self.assertEqual((self.head(), self.overlay_head()), (new, tip))

    def test_a_missing_overlay_is_a_condition_and_holds_nothing(self) -> None:
        shutil.rmtree(self.overlay)
        new = self.commit_upstream("change a tool", scripts__tool="v2\n")
        messages = self.run_follow()
        self.assertEqual(self.head(), new)
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("is on main, but its private overlay is not followed", messages[0].splitlines()[0])
        self.assertIn("PRIVATE OVERLAY NOT FOLLOWED: ~/.dotfiles has no private overlay: ~/.dotfiles/.secrets does not exist", messages[0])
        self.assertIn(f"It fast-forwarded the checkout to {new[:12]} and changed nothing else", messages[0])
        self.assertEqual(self.state_data()["tools_ok_head"], new)
        self.assertEqual(self.run_follow(now=1_000_600.0), [], "an open condition is reported once")
        self.sh("git", "clone", "-q", str(self.overlay_origin), str(self.overlay))
        cleared = self.run_follow(now=1_001_200.0)
        self.assertEqual(len(cleared), 1, cleared)
        self.assertIn("PRIVATE OVERLAY NOT FOLLOWED cleared", cleared[0])

    def test_a_plain_secrets_directory_is_no_overlay(self) -> None:
        shutil.rmtree(self.overlay)
        (self.overlay / "dotfiles").mkdir(parents=True)
        new = self.commit_upstream("change a tool", scripts__tool="v2\n")
        messages = self.run_follow()
        self.assertEqual(self.head(), new)
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("~/.dotfiles/.secrets is not a git checkout of its own", messages[0])

    def test_a_failed_overlay_fetch_holds_nothing_and_is_reported_after_the_grace(self) -> None:
        self.sh("git", "remote", "set-url", "origin", str(self.home / "missing.git"), cwd=self.overlay)
        new = self.commit_upstream("change a tool", scripts__tool="v2\n")
        self.assertEqual(self.run_follow(now=1_000_000.0), [])
        self.assertEqual(self.head(), new)
        self.assertEqual(self.run_follow(now=1_000_600.0), [])
        messages = self.run_follow(now=1_001_200.0)
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("is on main, but its private overlay is not followed", messages[0].splitlines()[0])
        self.assertIn("PRIVATE OVERLAY NOT FOLLOWED: `git -C ~/.dotfiles/.secrets fetch` failed on the last 3 runs", messages[0])
        self.assertEqual(self.head(), new)

    def test_an_overlay_ahead_of_its_upstream_holds_nothing(self) -> None:
        (self.overlay / "dotfiles/extra").write_text("x\n")
        self.sh("git", "add", "dotfiles/extra", cwd=self.overlay)
        self.sh("git", "commit", "-q", "-m", "an unpushed overlay commit", cwd=self.overlay)
        new = self.commit_upstream("change a tool", scripts__tool="v2\n")
        messages = self.run_follow()
        self.assertEqual(self.head(), new)
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("is on main, but its private overlay is not followed", messages[0].splitlines()[0])
        self.assertIn("an unpushed overlay commit", messages[0])

    def test_a_diverged_overlay_is_reported_and_the_checkout_still_moves(self) -> None:
        self.commit_overlay("upstream's overlay commit", **{"dotfiles/env.sh": "EXAMPLE_HOST=devbox2\n"})
        (self.overlay / "dotfiles/extra").write_text("x\n")
        self.sh("git", "add", "dotfiles/extra", cwd=self.overlay)
        self.sh("git", "commit", "-q", "-m", "a local overlay commit", cwd=self.overlay)
        new = self.commit_upstream("change a tool", scripts__tool="v2\n")
        messages = self.run_follow()
        self.assertEqual(self.head(), new)
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("is on main, but its private overlay is not followed", messages[0].splitlines()[0])
        self.assertIn("this tool never rebases", messages[0])

    def test_an_overlay_with_no_env_sh_is_reported_and_holds_nothing(self) -> None:
        """The upgrade's stale-unmerged case: the overlay is at its upstream's tip, and that tip
        predates the move of the private values into it (no dotfiles/env.sh)."""
        (self.overlay_upstream / "dotfiles/env.sh").unlink()
        tip = self.commit_overlay("an overlay from before the move")
        new = self.commit_upstream("change a tool", scripts__tool="v2\n")
        messages = self.run_follow()
        self.assertEqual((self.head(), self.overlay_head()), (new, tip), "nothing is held")
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("is on main, but its private overlay is not followed", messages[0].splitlines()[0])
        self.assertIn(
            "PRIVATE OVERLAY NOT FOLLOWED: ~/.dotfiles/.secrets has no dotfiles/env.sh: it predates the move", messages[0]
        )
        self.assertIn("lacks it too: check out the overlay branch that has it", messages[0])
        self.assertEqual(self.state_data()["tools_ok_head"], new)
        self.assertEqual(self.run_follow(now=1_000_600.0), [], "an open condition is reported once")
        self.commit_overlay("the move", **{"dotfiles/env.sh": "EXAMPLE_HOST=devbox\n"})
        cleared = self.run_follow(now=1_001_200.0)
        self.assertEqual(len(cleared), 1, cleared)
        self.assertIn("PRIVATE OVERLAY NOT FOLLOWED cleared", cleared[0])

    def test_an_env_sh_deleted_here_names_the_restore(self) -> None:
        (self.overlay / "dotfiles/env.sh").unlink()
        messages = self.run_follow()
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("has no dotfiles/env.sh", messages[0])
        self.assertIn("-- dotfiles/env.sh)", messages[0])

    def test_another_checkout_whose_overlay_has_no_env_sh_only_logs_it(self) -> None:
        other = self.other_checkout()
        self.sh("git", "clone", "-q", str(self.overlay_origin), str(other / ".secrets"))
        (other / ".secrets/dotfiles/env.sh").unlink()
        lines = self.logged_run(1_000_000.0, repo=other)
        self.assertTrue([line for line in lines if line.startswith("overlay: ") and "has no dotfiles/env.sh: it predates" in line], lines)
        self.assertFalse([line for line in lines if "PRIVATE OVERLAY NOT FOLLOWED" in line], lines)

    def test_an_overlay_fast_forward_alone_runs_the_tools_step(self) -> None:
        """The overlay's rules, links and installer change with it, so a run that fast-forwards
        only the overlay runs the tools step again; control: a run that moves nothing does not."""
        self.assertEqual(self.run_follow(now=1_000_000.0), [])
        self.assertEqual(self.run_follow(now=1_000_600.0), [])
        self.assertEqual(len(self.systemctl_log.read_text().splitlines()), 1, "control: tools ran once, at HEAD")
        tip = self.commit_overlay("a new value", **{"dotfiles/env.sh": "EXAMPLE_HOST=devbox2\n"})
        lines = self.logged_run(1_001_200.0)
        self.assertEqual(self.overlay_head(), tip)
        self.assertEqual(len(self.systemctl_log.read_text().splitlines()), 2, lines)
        self.assertIn(TOOLS_PASSED, lines)


class OverlayHoldsNothing(Harness):
    """The overlay's state never holds or fails the checkout's own update: a public change is
    judged and moved as on main 5da7740d, which had no overlay step, and the overlay's problem is
    its own condition, PRIVATE OVERLAY NOT FOLLOWED, said once.

    On 5da7740d each case below, run as main() runs it, exits 0. The unrelated change
    fast-forwards and reports nothing, with or without a .secrets clone; the change to
    secrets.env leaves HEAD and the copy as they were, with one report: DOTFILES NOT FOLLOWING
    MAIN, MAIN CHANGES A KEPT FILE."""

    def follow_main(self) -> tuple[int, list[str]]:
        """One run of main() as the unit starts it, on this case's state: (its exit code, its reports)."""
        reports: list[str] = []
        run_once = FOLLOW.run_once

        def recorded(options: argparse.Namespace) -> list[str]:
            reports.extend(run_once(options))
            return reports

        with (
            unittest.mock.patch.object(sys, "argv", ["dotfiles-follow", "--state", str(self.state)]),
            unittest.mock.patch.object(FOLLOW.time, "time", lambda: 1_000_000.0),
            unittest.mock.patch.object(FOLLOW, "run_once", recorded),
        ):
            code = FOLLOW.main()
        return code, reports

    def test_an_overlay_with_no_upstream_lets_an_unrelated_change_move_as_on_main(self) -> None:
        overlay = self.overlay_head()
        self.sh("git", "branch", "--unset-upstream", cwd=self.overlay)
        new = self.commit_upstream("an unrelated change", **{"other.txt": "an unrelated change\n"})
        code, reports = self.follow_main()
        self.assertEqual((code, self.head(), self.overlay_head()), (0, new, overlay))
        self.assertEqual((self.repo / "other.txt").read_text(), "an unrelated change\n")
        self.assertEqual(self.state_data()["tools_ok_head"], new, "the tools step ran at the new HEAD")
        self.assertEqual(len(reports), 1, reports)
        self.assertIn("is on main, but its private overlay is not followed", reports[0].splitlines()[0])
        self.assertEqual(reports[0].count("PRIVATE OVERLAY NOT FOLLOWED: "), 1, reports[0])
        self.assertIn("PRIVATE OVERLAY NOT FOLLOWED: ~/.dotfiles/.secrets has no upstream branch", reports[0])
        self.assertIn(f"It fast-forwarded the checkout to {new[:12]} and changed nothing else", reports[0])
        self.assertEqual(sorted(self.state_data()["incidents"]), ["overlay"])

    def test_no_overlay_lets_an_unrelated_change_move_as_on_main(self) -> None:
        shutil.rmtree(self.overlay)
        new = self.commit_upstream("an unrelated change", **{"other.txt": "an unrelated change\n"})
        code, reports = self.follow_main()
        self.assertEqual((code, self.head()), (0, new))
        self.assertEqual(self.state_data()["tools_ok_head"], new, "the tools step ran at the new HEAD")
        self.assertEqual(len(reports), 1, reports)
        self.assertIn("is on main, but its private overlay is not followed", reports[0].splitlines()[0])
        self.assertEqual(reports[0].count("PRIVATE OVERLAY NOT FOLLOWED: "), 1, reports[0])
        self.assertIn("PRIVATE OVERLAY NOT FOLLOWED: ~/.dotfiles has no private overlay", reports[0])
        self.assertEqual(sorted(self.state_data()["incidents"]), ["overlay"])

    def test_a_change_to_a_kept_file_is_held_as_on_main_beside_an_overlay_with_no_upstream(self) -> None:
        old = self.head()
        self.sh("git", "branch", "--unset-upstream", cwd=self.overlay)
        self.commit_upstream("rotate a key", **{"secrets.env": "COMMITTED=2\n"})
        code, reports = self.follow_main()
        self.assertEqual((code, self.head()), (0, old))
        self.assertEqual((self.repo / "secrets.env").read_text(), "COMMITTED=1\nWORKING_COPY=1\n")
        self.assertEqual(len(reports), 1, reports)
        self.assertIn("DOTFILES NOT FOLLOWING MAIN", reports[0].splitlines()[0])
        self.assertIn("MAIN CHANGES A KEPT FILE: ", reports[0])
        self.assertIn("changes secrets.env, which differs here on purpose", reports[0])
        self.assertEqual(reports[0].count("PRIVATE OVERLAY NOT FOLLOWED: "), 1, reports[0])
        self.assertNotIn("is not fast-forwarded while its overlay is not current", reports[0])
        self.assertEqual(sorted(self.state_data()["incidents"]), ["kept-file", "overlay"])


OVERLAY_INSTALLER = """#!/bin/sh
echo "overlay install $DOTFILES_DIR" >> "$FAKE_LOG"
[ "${FAKE_OVERLAY_RC:-0}" = 0 ] || echo "overlay: a step failed" >&2
exit "${FAKE_OVERLAY_RC:-0}"
"""

RECORDING_RELINK = """#!/bin/sh
reloaded=no
[ ! -e "$FAKE_SYSTEMCTL_LOG" ] || reloaded=yes
echo "relink $DOTFILES_DIR reloaded=$reloaded" >> "$FAKE_LOG"
echo "overlay-relink: a link moved"
exit "${FAKE_RELINK_RC:-0}"
"""


class ToolsHooks(Harness):
    """The tools step's parts beside mise and Bun, for ~/.dotfiles: the user manager's reload
    first, Claude Code's plugin updater, and the overlay's installer last."""

    def with_overlay_installer(self) -> None:
        self.commit_overlay("an installer", **{"dotfiles/install.sh": OVERLAY_INSTALLER})
        self.sh("git", "pull", "-q", "--ff-only", cwd=self.overlay)

    def fake_lines(self) -> list[str]:
        return self.fake_log.read_text().splitlines() if self.fake_log.exists() else []

    def test_the_overlay_installer_runs_last_with_dotfiles_dir(self) -> None:
        self.with_overlay_installer()
        new = self.commit_upstream("change a tool", scripts__tool="v2\n")
        lines = self.logged_run(1_000_000.0)
        self.assertEqual(self.head(), new)
        fake = self.fake_lines()
        self.assertEqual(fake[-2:], ["ls --missing", f"overlay install {self.repo}"])
        self.assertIn("overlay: bash .secrets/dotfiles/install.sh passed", lines)
        self.assertIn(TOOLS_PASSED, lines)

    def test_a_failing_overlay_installer_fails_the_tools_step(self) -> None:
        self.with_overlay_installer()
        os.environ["FAKE_OVERLAY_RC"] = "3"
        new = self.commit_upstream("change a tool", scripts__tool="v2\n")
        messages = self.run_follow()
        self.assertEqual(self.head(), new)
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("is on main, but a post-update step failed", messages[0].splitlines()[0])
        self.assertIn("TOOLS NOT INSTALLED: `bash .secrets/dotfiles/install.sh` in ~/.dotfiles exited 3:", messages[0])
        self.assertIn("overlay: a step failed", messages[0])
        os.environ["FAKE_OVERLAY_RC"] = "0"
        cleared = self.run_follow(now=1_000_600.0)
        self.assertEqual(len(cleared), 1, cleared)
        self.assertIn("TOOLS NOT INSTALLED cleared", cleared[0])

    def test_an_overlay_without_an_installer_runs_none(self) -> None:
        self.commit_upstream("change a tool", scripts__tool="v2\n")
        lines = self.logged_run(1_000_000.0)
        self.assertIn("overlay: ~/.dotfiles has no .secrets/dotfiles/install.sh; nothing to run", lines)
        self.assertFalse([line for line in self.fake_lines() if line.startswith("overlay install")])
        self.assertIn(TOOLS_PASSED, lines)

    def test_another_checkout_runs_no_overlay_installer_and_reloads_nothing(self) -> None:
        other = self.other_checkout()
        (other / ".secrets/dotfiles").mkdir(parents=True)
        (other / ".secrets/dotfiles/install.sh").write_text(OVERLAY_INSTALLER)
        lines = self.logged_run(1_000_000.0, repo=other)
        self.assertIn(f"overlay: {other} is not ~/.dotfiles; its .secrets/dotfiles/install.sh not run", lines)
        self.assertIn(f"units: {other} is not ~/.dotfiles; user manager not reloaded", lines)
        self.assertFalse([line for line in self.fake_lines() if line.startswith("overlay install")])
        self.assertFalse(self.systemctl_log.exists())
        self.assertIn(tools_passed_in(other), lines)

    def test_a_legion_profile_skips_only_the_omp_plugin_commands(self) -> None:
        """A machine whose omp profile file says legion runs no omp plugin command; Claude Code's
        updater, the pin check and the overlay's installer run, and install_tools returns what it
        returns for the default profile. Before, the skip returned a failure ahead of them."""
        self.with_overlay_installer()
        updater = self.repo / "scripts/claude-plugins-update"
        updater.write_text('#!/bin/sh\necho "claude-plugins-update $DOTFILES_DIR" >> "$FAKE_LOG"\n')
        updater.chmod(0o755)
        profile = Path(os.environ["XDG_CONFIG_HOME"]) / "omp/profile"
        profile.parent.mkdir(parents=True)
        skipped = "plugins: omp plugin commands are not run because the machine profile is legion"
        results: dict[str, tuple[str, list[str]]] = {}
        said: dict[str, bool] = {}
        for name in ("default", "legion"):
            profile.write_text(f"{name}\n")
            self.fake_log.unlink(missing_ok=True)
            with unittest.mock.patch.object(FOLLOW, "log", wraps=FOLLOW.log) as logged:
                why = FOLLOW.install_tools(self.repo, self.options())
            ran = [line for line in self.fake_lines() if line.startswith(("claude-plugins-update", "ls --missing", "overlay install"))]
            results[name] = (why, ran)
            said[name] = skipped in [call.args[0] for call in logged.call_args_list]
        self.assertEqual(results["legion"], results["default"])
        self.assertEqual(
            results["legion"],
            ("", [f"claude-plugins-update {self.repo}", "ls --missing", f"overlay install {self.repo}"]),
        )
        self.assertEqual(said, {"default": False, "legion": True})

    def test_the_user_manager_is_reloaded_first(self) -> None:
        self.commit_upstream("change a tool", scripts__tool="v2\n")
        lines = self.logged_run(1_000_000.0)
        self.assertEqual(self.systemctl_log.read_text().splitlines(), ["systemctl --user daemon-reload"])
        self.assertIn("units: systemctl --user daemon-reload passed", lines)

    def test_a_machine_with_no_user_manager_skips_the_reload(self) -> None:
        os.environ["FAKE_SYSTEMCTL_RC"] = "1"
        os.environ["FAKE_SYSTEMCTL_OUT"] = "Failed to connect to user scope bus via local transport: No such file or directory"
        self.commit_upstream("change a tool", scripts__tool="v2\n")
        lines = self.logged_run(1_000_000.0)
        self.assertIn(
            "units: no user manager to reload here: Failed to connect to user scope bus via local transport: No such file or directory",
            lines,
        )
        self.assertIn(TOOLS_PASSED, lines)

    def test_a_failed_reload_fails_the_tools_step(self) -> None:
        os.environ["FAKE_SYSTEMCTL_RC"] = "1"
        os.environ["FAKE_SYSTEMCTL_OUT"] = "Failed to reload daemon: Access denied"
        self.commit_upstream("change a tool", scripts__tool="v2\n")
        messages = self.run_follow()
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("TOOLS NOT INSTALLED: `systemctl --user daemon-reload` exited 1:", messages[0])
        self.assertIn("Access denied", messages[0])
        self.assertNotIn("install", self.fake_lines(), "nothing after the reload ran")

    def test_a_failed_claude_plugin_update_fails_the_tools_step(self) -> None:
        updater = '#!/bin/sh\necho "claude update $DOTFILES_DIR" >> "$FAKE_LOG"\necho "claude: no such plugin" >&2\nexit 2\n'
        self.commit_upstream("an updater", **{"scripts/claude-plugins-update": updater})
        (self.upstream / "scripts/claude-plugins-update").chmod(0o755)
        self.commit_upstream("make it executable")
        messages = self.run_follow()
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("TOOLS NOT INSTALLED: `scripts/claude-plugins-update` exited 2:", messages[0])
        self.assertIn("claude: no such plugin", messages[0])
        self.assertIn(f"claude update {self.repo}", self.fake_lines())

    def with_relink(self) -> str:
        self.commit_upstream("a relinker", **{"scripts/overlay-relink": RECORDING_RELINK})
        (self.upstream / "scripts/overlay-relink").chmod(0o755)
        return self.commit_upstream("make it executable")

    def test_overlay_relink_runs_before_the_reload_and_mise(self) -> None:
        new = self.with_relink()
        lines = self.logged_run(1_000_000.0)
        self.assertEqual(self.head(), new)
        fake = self.fake_lines()
        self.assertIn(f"relink {self.repo} reloaded=no", fake, "the user manager reloads after the relink")
        self.assertEqual(self.systemctl_log.read_text().splitlines(), ["systemctl --user daemon-reload"])
        self.assertLess(fake.index(f"relink {self.repo} reloaded=no"), fake.index("install"), fake)
        self.assertIn("relink: overlay-relink: a link moved", lines)
        self.assertIn(TOOLS_PASSED, lines)

    def test_a_failed_overlay_relink_fails_the_tools_step(self) -> None:
        os.environ["FAKE_RELINK_RC"] = "4"
        self.with_relink()
        messages = self.run_follow()
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("TOOLS NOT INSTALLED: `scripts/overlay-relink` in ~/.dotfiles exited 4:", messages[0])
        self.assertNotIn("install", self.fake_lines(), "nothing after the relink ran")
        self.assertFalse(self.systemctl_log.exists(), "no reload after a failed relink")

    def test_another_checkout_runs_no_overlay_relink(self) -> None:
        self.with_relink()
        other = self.other_checkout()
        self.assertTrue((other / "scripts/overlay-relink").is_file(), "control: the clone has it")
        self.logged_run(1_000_000.0, repo=other)
        self.assertFalse([line for line in self.fake_lines() if line.startswith("relink ")])

    def overlay_installs(self) -> int:
        return len([line for line in self.fake_lines() if line.startswith("overlay install")])

    def test_an_overlay_a_person_updated_by_hand_runs_the_tools_step_again(self) -> None:
        """The review's case: a tools pass kept by HEAD alone let the recovery that
        dotfiles_overlay_missing names, `git -C ~/.dotfiles/.secrets pull --ff-only`, leave HEAD
        where it was, the run said ok, and the overlay's installer never ran. The pass is kept by
        the pair (HEAD, the overlay's HEAD). Control: a run that moves neither skips the step."""
        self.with_overlay_installer()
        before = self.overlay_head()
        self.assertEqual(self.run_follow(now=1_000_000.0), [])
        self.assertEqual(self.overlay_installs(), 1)
        self.assertEqual(self.state_data()["tools_ok_overlay"], before)
        lines = self.logged_run(1_000_600.0)
        self.assertEqual(self.overlay_installs(), 1, "control: nothing moved, so the tools step is skipped")
        self.assertNotIn(TOOLS_PASSED, lines)
        head = self.head()
        tip = self.commit_overlay("a new value", **{"dotfiles/env.sh": "EXAMPLE_HOST=devbox2\n"})
        self.sh("git", "pull", "-q", "--ff-only", cwd=self.overlay)
        lines = self.logged_run(1_001_200.0)
        self.assertEqual((self.head(), self.overlay_head()), (head, tip))
        self.assertTrue([line for line in lines if "; overlay: current;" in line], "the run itself moved nothing")
        self.assertEqual(self.overlay_installs(), 2, lines)
        self.assertIn(
            f"tools: the private overlay is at {tip[:12]}, and the last tools pass at this HEAD had it at"
            f" {before[:12]}; the tools step runs again",
            lines,
        )
        self.assertIn(TOOLS_PASSED, lines)
        self.assertEqual((self.state_data()["tools_ok_overlay"], self.state_data()["last_outcome"]), (tip, "ok"))
        self.logged_run(1_001_800.0)
        self.assertEqual(self.overlay_installs(), 2, "the new pair is recorded, so the next run skips the step")

    def test_an_overlay_that_appears_runs_the_tools_step_again(self) -> None:
        self.with_overlay_installer()
        aside = Path(self.tmp.name) / "overlay-aside"
        self.overlay.rename(aside)
        messages = self.run_follow(now=1_000_000.0)
        self.assertIn("~/.dotfiles has no private overlay", messages[0])
        self.assertEqual(self.state_data()["tools_ok_overlay"], "absent")
        self.assertEqual(self.overlay_installs(), 0)
        aside.rename(self.overlay)
        cleared = self.run_follow(now=1_000_600.0)
        self.assertIn("PRIVATE OVERLAY NOT FOLLOWED cleared", cleared[0])
        self.assertEqual(self.overlay_installs(), 1)
        self.assertEqual(self.state_data()["tools_ok_overlay"], self.overlay_head())

    def test_a_state_file_from_before_the_pair_runs_the_tools_step_once(self) -> None:
        self.with_overlay_installer()
        self.state.write_text(json.dumps({"tools_ok_head": self.head()}))
        lines = self.logged_run(1_000_000.0)
        self.assertEqual(self.overlay_installs(), 1, lines)
        self.assertIn(
            f"tools: the private overlay is at {self.overlay_head()[:12]}, and the last tools pass at this HEAD"
            " had it at no recorded commit; the tools step runs again",
            lines,
        )
        self.logged_run(1_000_600.0)
        self.assertEqual(self.overlay_installs(), 1, "the pair is recorded now, so the next run skips the step")

    def test_a_condition_still_open_for_a_new_reason_logs_the_reason_once(self) -> None:
        """A condition is reported once, when it opens. A later run that finds it for another reason
        logs one line with that reason and sends nothing; a run that finds the same reason logs none."""
        os.environ["FAKE_MISE_RC"] = "1"
        messages = self.run_follow(now=1_000_000.0)
        self.assertEqual(len(messages), 1, messages)
        self.assertIn("TOOLS NOT INSTALLED: `mise install` in ~/.dotfiles exited 1:", messages[0])
        os.environ["FAKE_MISE_RC"] = "0"
        os.environ["FAKE_BUN_RC"] = "1"
        lines = self.logged_run(1_000_600.0)
        still = [line for line in lines if line.startswith("TOOLS NOT INSTALLED is still open, now because: ")]
        self.assertEqual(len(still), 1, lines)
        self.assertIn("`bun install --frozen-lockfile` in ~/.dotfiles/omp/plugins exited 1:", still[0])
        self.assertEqual(self.state_data()["incidents"]["tools"]["why"], still[0].partition("now because: ")[2])
        self.assertEqual(self.state_data()["incidents"]["tools"]["opened_at"], 1_000_000.0)
        lines = self.logged_run(1_001_200.0)
        self.assertEqual([line for line in lines if "is still open" in line], [], "the same reason again: no line")


STATE_PRIOR = {"last_run": 990_000.0, "incidents": {"tools": {"why": "open", "opened_at": 1.0}}}


class StateFile(Harness):
    """Round 2, the review's finding 4: the run's lock is a separate, stable file, and the state is
    replaced whole (temp file, fsync, os.replace, directory fsync)."""

    def interrupted_commit(self, where: str) -> None:
        self.state.write_text(json.dumps(STATE_PRIOR))
        state = FOLLOW.State(self.state)
        self.assertTrue(state.locked)
        state.data["last_run"] = 1_000_000.0
        state.data["incidents"].pop("tools")

        def half_dump(data, handle, **kwargs):
            handle.write("{")
            handle.flush()
            raise RuntimeError("interrupted mid-write")

        def failed_replace(src, dst):
            raise RuntimeError("interrupted before the rename")

        target = (FOLLOW.json, "dump", half_dump) if where == "dump" else (FOLLOW.os, "replace", failed_replace)
        try:
            with unittest.mock.patch.object(*target), self.assertRaises(RuntimeError):
                state.commit()
        finally:
            state.close()
        self.assertEqual(json.loads(self.state.read_text()), STATE_PRIOR)
        self.assertEqual(sorted(p.name for p in self.state.parent.glob(f".{self.state.name}.*")), [], "a temp file was left")
        again = FOLLOW.State(self.state)
        try:
            self.assertEqual(again.data, STATE_PRIOR)
        finally:
            again.close()

    def test_a_write_interrupted_mid_serialization_leaves_the_old_state_whole(self) -> None:
        self.interrupted_commit("dump")

    def test_a_write_interrupted_before_the_rename_leaves_the_old_state_whole(self) -> None:
        self.interrupted_commit("replace")

    def test_a_commit_replaces_the_state_whole_and_the_lock_holds_across_it(self) -> None:
        self.state.write_text(json.dumps(STATE_PRIOR))
        inode = self.state.stat().st_ino
        state = FOLLOW.State(self.state)
        try:
            state.data["last_run"] = 1_000_000.0
            state.commit()
            self.assertNotEqual(self.state.stat().st_ino, inode, "the state file was rewritten in place")
            self.assertEqual(self.state_data()["last_run"], 1_000_000.0)
            self.assertEqual(self.state_data()["incidents"], STATE_PRIOR["incidents"])
            self.assertTrue(self.state.with_name(self.state.name + ".lock").is_file())
            other = FOLLOW.State(self.state)
            try:
                self.assertFalse(other.locked, "a second run took the lock after the state was replaced")
            finally:
                other.close()
        finally:
            state.close()
        third = FOLLOW.State(self.state)
        try:
            self.assertTrue(third.locked)
            self.assertEqual(third.data["last_run"], 1_000_000.0)
        finally:
            third.close()


class DefaultStateFile(Harness):
    """The state file of a run with no --state is per checkout: ~/.dotfiles
    keeps DEFAULT_STATE, the timer's file, and any other checkout gets a file of its own beside it.
    Before, the default did not depend on --repo, and --repo defaults to $DOTFILES_DIR, so a run of
    another checkout on the default opened and cleared ~/.dotfiles's conditions, overwrote its head,
    target, last outcome, fetch failures and last run, and held its lock. Each run here is main()
    with no --state and DEFAULT_STATE at a scratch path."""

    def setUp(self) -> None:
        super().setUp()
        self.default = Path(self.tmp.name) / "default-state" / "dotfiles-follow" / "state.json"

    def main_on_the_default(self, *argv: str, now: float, default: Path | None = None) -> None:
        """One run of main() at NOW, started with ARGV and no --state, with DEFAULT_STATE at
        DEFAULT (this case's scratch path when none)."""
        args = ["dotfiles-follow", *argv]
        with (
            unittest.mock.patch.object(sys, "argv", args),
            unittest.mock.patch.object(FOLLOW, "DEFAULT_STATE", default or self.default),
            unittest.mock.patch.object(FOLLOW.time, "time", lambda: now),
        ):
            self.assertEqual(FOLLOW.main(), 0)

    def state_files(self) -> dict[str, bytes]:
        """Every state file in DEFAULT_STATE's directory, by name, with its bytes (a lock file or a
        temporary file is not one)."""
        directory = self.default.parent
        return {path.name: path.read_bytes() for path in sorted(directory.glob("*.json"))} if directory.is_dir() else {}

    def test_another_checkout_leaves_the_home_dotfiles_state_file_byte_identical(self) -> None:
        self.commit_upstream("change a tool", scripts__tool="v2\n")
        (self.repo / "scripts/tool").write_text("edited here\n")
        self.main_on_the_default(now=1_000_000.0)
        self.assertIn("dirty", json.loads(self.default.read_text())["incidents"])
        held = self.default.read_bytes()
        other = self.other_checkout()
        other_head = self.sh("git", "rev-parse", "HEAD", cwd=other)
        rows = (("--repo", ("--repo", str(other)), {}, 1_000_600.0), ("DOTFILES_DIR", (), {"DOTFILES_DIR": str(other)}, 1_001_200.0))
        for named, argv, environ, now in rows:
            with self.subTest(named=named):
                with unittest.mock.patch.dict(os.environ, environ):
                    self.main_on_the_default(*argv, now=now)
                self.assertEqual(self.default.read_bytes(), held, "a run of another checkout wrote ~/.dotfiles's state file")
                own = {name: json.loads(data) for name, data in self.state_files().items() if name != self.default.name}
                self.assertEqual(len(own), 1, f"another checkout's own state file, beside the default: {sorted(self.state_files())}")
                data = next(iter(own.values()))
                self.assertEqual((data["head"], data["last_run"]), (other_head, now))

    def test_home_dotfiles_writes_the_default_state_file_and_no_other(self) -> None:
        spelled = f"{self.home}/../{self.home.name}/.dotfiles"
        self.assertNotEqual(Path(spelled), self.repo)
        for index, argv in enumerate(((), ("--repo", str(self.repo)), ("--repo", spelled))):
            with self.subTest(argv=argv):
                default = Path(self.tmp.name) / f"default-{index}" / "dotfiles-follow" / "state.json"
                self.main_on_the_default(*argv, now=1_000_000.0 + 600 * index, default=default)
                self.assertEqual(sorted(path.name for path in default.parent.iterdir()), ["state.json", "state.json.lock"])
                data = json.loads(default.read_text())
                self.assertEqual((data["head"], data["last_run"]), (self.head(), 1_000_000.0 + 600 * index))

    def test_each_other_checkout_keeps_one_state_file_of_its_own(self) -> None:
        other = self.other_checkout()
        second = Path(self.tmp.name) / "other-2"
        self.sh("git", "clone", "-q", str(Path(self.tmp.name) / "other-origin.git"), str(second))
        runs = (
            ("first run", other, 1_000_000.0),
            ("second run", other, 1_000_600.0),
            ("another spelling", Path(f"{other}/../{other.name}"), 1_001_200.0),
        )
        names = set()
        for run, repo, now in runs:
            with self.subTest(run=run):
                self.main_on_the_default("--repo", str(repo), now=now)
                files = self.state_files()
                self.assertEqual(len(files), 1, sorted(files))
                names |= files.keys()
                self.assertEqual(len(names), 1, f"one checkout used more than one state file: {sorted(names)}")
                self.assertEqual(json.loads(next(iter(files.values())))["last_run"], now)
        self.assertNotIn(self.default.name, names)
        first = self.state_files()
        with self.subTest(run="a second checkout"):
            self.main_on_the_default("--repo", str(second), now=1_001_800.0)
            both = self.state_files()
            self.assertEqual(len(both), 2, sorted(both))
            self.assertEqual({name: both[name] for name in first}, first)
            (new,) = both.keys() - first.keys()
            self.assertEqual(json.loads(both[new])["last_run"], 1_001_800.0)
        self.assertFalse(self.default.exists(), "a run of another checkout wrote ~/.dotfiles's state file")

    def test_a_checkout_path_that_is_not_utf8_keeps_a_state_file_of_its_own(self) -> None:
        driver = (
            "import sys; from pathlib import Path; from scripts.tests.test_dotfiles_follow import FOLLOW;"
            " FOLLOW.DEFAULT_STATE = Path(sys.argv.pop(1)); raise SystemExit(FOLLOW.main())"
        )
        for name in (b"clone-\xc3\xa9", b"clone-\xe9\xff"):
            with self.subTest(name=name):
                clone = Path(self.tmp.name) / os.fsdecode(name)
                self.sh("git", "clone", "-q", str(self.origin), str(clone))
                printed = subprocess.run(
                    ["sh", "-c", 'printf %s "$(realpath "$1")" | sha256sum | cut -c1-16', "_", clone],
                    check=True, capture_output=True,
                ).stdout.decode().strip()
                own = self.default.with_name(f"state-{printed}.json")
                with unittest.mock.patch.object(FOLLOW, "DEFAULT_STATE", self.default):
                    self.assertEqual(FOLLOW.default_state(clone), own)
                run = subprocess.run(
                    [sys.executable, "-c", driver, str(self.default), "--repo", str(clone)],
                    cwd=DOTFILES, capture_output=True, timeout=300,
                    env={**os.environ, "PYTHONPATH": str(DOTFILES), "PYTHONIOENCODING": "utf-8:strict"},
                )
                output = (run.stdout + run.stderr).decode(errors="backslashreplace")
                self.assertEqual(run.returncode, 0, output)
                self.assertIn(os.fsencode(clone), run.stdout)
                self.assertEqual(json.loads(own.read_text())["head"], self.sh("git", "rev-parse", "HEAD", cwd=clone))


class TargetBytes(Harness):
    """A tracked file edited in place to exactly the bytes main holds: on 2026-11-03 a hand install
    of pi-envoy 15.5.0 on a dev box wrote main's new omp/plugins/package.json and bun.lock 69 s
    after the pin was pushed, and the follower stopped until a person discarded the edits."""

    def pin_upstream(self) -> str:
        return self.commit_upstream(
            "omp/plugins: pi-envoy 15.5.0",
            omp__plugins__package_json=PLUGINS_V2,
            omp__plugins__bun_lock=LOCK_V2,
        )

    def commit_upstream(self, message: str, **files: str) -> str:
        renamed = {
            name.replace("package_json", "package.json").replace("bun_lock", "bun.lock"): body
            for name, body in files.items()
        }
        return super().commit_upstream(message, **renamed)

    def test_an_edit_equal_to_main_is_discarded_and_the_fast_forward_goes_on(self) -> None:
        new = self.pin_upstream()
        plugins = self.repo / "omp/plugins"
        (plugins / "package.json").write_text(PLUGINS_V2)
        (plugins / "bun.lock").write_text(LOCK_V2)
        with unittest.mock.patch.object(FOLLOW, "log", wraps=FOLLOW.log) as logged:
            messages = self.run_follow()
        notes = [call.args[0] for call in logged.call_args_list if call.args[0].startswith("note:")]
        print(f"\n===== edit equal to main: {len(messages)} message(s); log notes:", file=sys.stderr)
        for line in notes:
            print(f"  {line}", file=sys.stderr)
        self.assertEqual(messages, [])
        self.assertEqual(self.head(), new)
        self.assertEqual(len(notes), 1)
        self.assertIn("omp/plugins/bun.lock, omp/plugins/package.json held the bytes of", notes[0])
        self.assertEqual((plugins / "package.json").read_text(), PLUGINS_V2)
        self.assertEqual((plugins / "bun.lock").read_text(), LOCK_V2)
        self.assertEqual(self.sh("git", "status", "--porcelain", cwd=self.repo), "M secrets.env")
        self.assertEqual(self.state_data()["last_outcome"], "ok")
        self.assertIn("bun install --frozen-lockfile in omp/plugins", self.fake_log.read_text())

    def test_an_edit_that_differs_from_main_still_refuses(self) -> None:
        self.pin_upstream()
        (self.repo / "omp/plugins/package.json").write_text(PLUGINS_V2.replace("15.5.0", "15.6.0"))
        self.assert_refused("edit that differs from main", "UNCOMMITTED CHANGES", " M omp/plugins/package.json")

    def test_one_equal_edit_beside_one_that_differs_refuses_and_discards_neither(self) -> None:
        self.pin_upstream()
        (self.repo / "omp/plugins/package.json").write_text(PLUGINS_V2)
        (self.repo / "omp/plugins/bun.lock").write_text("hand edit\n")
        messages = self.assert_refused("equal edit beside a different one", "UNCOMMITTED CHANGES", " M omp/plugins/bun.lock")
        self.assertNotIn(" M omp/plugins/package.json", messages[0])
        self.assertIn("omp/plugins/package.json (their edits are discarded at the fast-forward)", messages[0])
        self.assertEqual((self.repo / "omp/plugins/package.json").read_text(), PLUGINS_V2)

    def test_an_equal_edit_with_another_mode_still_refuses(self) -> None:
        self.pin_upstream()
        path = self.repo / "omp/plugins/package.json"
        path.write_text(PLUGINS_V2)
        path.chmod(0o755)
        self.assert_refused("equal bytes, other mode", "UNCOMMITTED CHANGES", " M omp/plugins/package.json")

    def test_a_frozen_plugin_install_failure_is_reported(self) -> None:
        self.pin_upstream()
        os.environ["FAKE_BUN_RC"] = "1"
        messages = self.run_follow()
        self.assertEqual(len(messages), 1)
        self.assertIn("is on main, but a post-update step failed", messages[0].splitlines()[0])
        self.assertNotIn("NOT FOLLOWING MAIN", messages[0].splitlines()[0])
        self.assertIn("TOOLS NOT INSTALLED", messages[0])
        self.assertIn("bun install --frozen-lockfile", messages[0])
        self.assertIn("lockfile is frozen", messages[0])


OMP_WORKSPACES = 'workspaces = "~/.worktrees/oh-my-pi"'
REGISTRY_V1 = f"""[repos.hawk]
upstream = "https://example.com/hawk"
workspaces = "~/.worktrees/hawk"

[repos.oh-my-pi]
upstream = "https://example.com/oh-my-pi"
release_branch = "sami"
{OMP_WORKSPACES}
"""
REGISTRY_V2 = REGISTRY_V1.replace('release_branch = "sami"', 'release_branch = "sami-2"')
REGISTRY_COPY = Path(".config/knives/repos.toml")
REGISTRY_RECORD = Path(".config/knives/repos.toml.source-sha256")


def add_registry_render(upstream: Path) -> None:
    """Put the real scripts/knives-registry-render (its mode kept) and the installers/lib.sh and
    scripts/overlay-env.sh it sources into UPSTREAM; the caller commits them."""
    for name in ("scripts/knives-registry-render", "scripts/overlay-env.sh", "installers/lib.sh"):
        (upstream / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(DOTFILES / name, upstream / name)


class RegistryCopy:
    """$HOME/.config/knives as the render must leave it, worked out here, never by running the
    render: the one oracle of the render, which test_dotfiles_follow_jj, test_dotfiles_tools and
    test_knives_installer use too. Mixed into a test case whose `home` is the HOME the render runs
    with; a method given HOME works it out for that home instead. `nvme_root` is where the render
    looks for the big local disk's directory: /mnt/nvme, as when KNIVES_REGISTRY_NVME_ROOT is not
    set; a case that sets that variable sets `nvme_root` to the same path. `render_script` is the
    render the case ran, whose bytes are the render's rule: the oracle hashes them and never runs
    them."""

    home: Path
    nvme_root = Path("/mnt/nvme")

    @property
    def copy(self) -> Path:
        return self.home / REGISTRY_COPY

    @property
    def render_record(self) -> Path:
        return self.home / REGISTRY_RECORD

    def workspaces(self, home: Path | None = None) -> str:
        """The oh-my-pi workspaces path the render writes for HOME: the big disk's directory, named
        for the home, where there is one and this user can make the workspaces under it (the
        deepest of the directories that exists is writable), else ~/.worktrees/oh-my-pi in full."""
        home = home or self.home
        nvme = self.nvme_root / home.name
        big = nvme / "omp-worktrees/branches"
        for path in (big, big.parent, nvme):
            if path.is_dir():
                return str(big) if os.access(path, os.W_OK) else f"{home}/.worktrees/oh-my-pi"
        return f"{home}/.worktrees/oh-my-pi"

    def render_script(self, home: Path | None = None) -> Path:
        """The render the case ran, in HOME's checkout: ~/.dotfiles/scripts/knives-registry-render.
        A case whose render is elsewhere overrides this."""
        return (home or self.home) / ".dotfiles/scripts/knives-registry-render"

    def rendered(self, source: str, home: Path | None = None) -> str:
        """SOURCE with the oh-my-pi workspaces line set to HOME's path."""
        where = self.workspaces(home)
        return "".join(
            f'workspaces = "{where}"\n' if line == OMP_WORKSPACES + "\n" else line
            for line in source.splitlines(keepends=True)
        )

    @staticmethod
    def identity(path: Path) -> tuple[int, int]:
        """(inode, mtime in ns): a file replaced or rewritten gets another."""
        st = path.stat()
        return st.st_ino, st.st_mtime_ns

    def assert_copy_renders(self, source: str, home: Path | None = None) -> None:
        """HOME's copy holds the render of SOURCE, and the record beside it what that render
        depends on (SOURCE's sha256, the workspaces path and the sha256 of the render script), the
        sha256 of the bytes it wrote, which a later render checks the copy against, and the real
        path of the file it rendered, where `knives register` tells a person to paste an entry."""
        home = home or self.home
        self.assertIn(OMP_WORKSPACES + "\n", source)
        self.assertNotIn(OMP_WORKSPACES, self.rendered(source, home))
        self.assertEqual((home / REGISTRY_COPY).read_text(), self.rendered(source, home))
        sha = hashlib.sha256(source.encode()).hexdigest()
        rule = hashlib.sha256(self.render_script(home).read_bytes()).hexdigest()
        copy = hashlib.sha256(self.rendered(source, home).encode()).hexdigest()
        source_path = (self.render_script(home).parent.parent / "knives/repos.toml").resolve()
        self.assertEqual(
            (home / REGISTRY_RECORD).read_text(),
            f"sha256 {sha}\nworkspaces {self.workspaces(home)}\nrender {rule}\ncopy {copy}\n"
            f"source {source_path}\n",
        )


class KnivesRegistry(RegistryCopy, Harness):
    """A dev box's copy of the knives registry, ~/.config/knives/repos.toml, follows the committed
    knives/repos.toml with no person's command: every run at HEAD runs
    the real scripts/knives-registry-render --if-changed after any fast-forward."""

    def setUp(self) -> None:
        super().setUp()
        add_registry_render(self.upstream)
        self.commit_upstream("knives registry", **{"knives/repos.toml": REGISTRY_V1})
        self.sh("git", "pull", "-q", "--ff-only", cwd=self.repo)

    def installs(self) -> int:
        """How many times the tools step ran `mise install`."""
        return self.fake_log.read_text().split("\n").count("install") if self.fake_log.exists() else 0

    def first_render(self) -> None:
        """A run that renders the registry the clone holds, with no sha256 record yet."""
        self.assertFalse(self.copy.exists())
        self.assertEqual(self.run_follow(), [])
        self.assert_copy_renders(REGISTRY_V1)

    def pull_registry_v2(self) -> str:
        return self.commit_upstream("knives: a new oh-my-pi release branch", **{"knives/repos.toml": REGISTRY_V2})

    def registry_status(self, logged: unittest.mock.Mock) -> str:
        """The one line the render logged about the copy. The fixture has no overlay, so the render
        also logs one line saying the copy leaves out the work entries; no other registry line."""
        rendered = [call.args[0] for call in logged.call_args_list if call.args[0].startswith("registry: ")]
        overlay = [line for line in rendered if "leaves out the work entries" in line]
        self.assertEqual(len(overlay), 1, rendered)
        status = [line for line in rendered if line not in overlay]
        self.assertEqual(len(status), 1, rendered)
        return status[0]

    def test_a_pull_that_changes_the_registry_writes_the_copy_in_the_fast_forward_run(self) -> None:
        self.first_render()
        before = self.identity(self.copy)
        new = self.pull_registry_v2()
        with unittest.mock.patch.object(FOLLOW, "log", wraps=FOLLOW.log) as logged:
            messages = self.run_follow(now=1_000_600.0)
        lines = [call.args[0] for call in logged.call_args_list]
        self.assertEqual(messages, [])
        self.assertEqual(self.head(), new)
        self.assert_copy_renders(REGISTRY_V2)
        self.assertNotEqual(self.identity(self.copy), before)
        sha = hashlib.sha256(REGISTRY_V2.encode()).hexdigest()
        wrote = f"registry: knives-registry-render: wrote ~/.config/knives/repos.toml from knives/repos.toml (sha256 {sha[:12]})"
        self.assertIn(wrote, lines)
        fast_forward = next(i for i, line in enumerate(lines) if line.startswith("fast-forwarded "))
        tools = next(i for i, line in enumerate(lines) if line.startswith("tools: "))
        self.assertLess(fast_forward, lines.index(wrote))
        self.assertLess(lines.index(wrote), tools)
        self.assertEqual(self.installs(), 2)

    def test_the_next_run_writes_nothing(self) -> None:
        self.first_render()
        self.pull_registry_v2()
        self.assertEqual(self.run_follow(now=1_000_600.0), [])
        self.assert_copy_renders(REGISTRY_V2)
        written = (self.identity(self.copy), self.identity(self.render_record))
        with unittest.mock.patch.object(FOLLOW, "log", wraps=FOLLOW.log) as logged:
            self.assertEqual(self.run_follow(now=1_001_200.0), [])
        self.assertEqual((self.identity(self.copy), self.identity(self.render_record)), written)
        status = self.registry_status(logged)
        self.assertIn("~/.config/knives/repos.toml unchanged:", status)
        self.assertTrue(status.endswith("; wrote nothing"), status)

    def test_a_copy_rendered_without_the_big_disk_is_rendered_again_once_it_is_there(self) -> None:
        self.nvme_root = Path(self.tmp.name) / "nvme"
        os.environ["KNIVES_REGISTRY_NVME_ROOT"] = str(self.nvme_root)
        self.first_render()
        self.assertIn(f'workspaces = "{self.home}/.worktrees/oh-my-pi"\n', self.copy.read_text())
        before = (self.identity(self.copy), self.identity(self.render_record))
        (self.nvme_root / self.home.name).mkdir(parents=True)
        with unittest.mock.patch.object(FOLLOW, "log", wraps=FOLLOW.log) as logged:
            self.assertEqual(self.run_follow(now=1_000_600.0), [])
        self.assert_copy_renders(REGISTRY_V1)
        big_disk = self.nvme_root / self.home.name / "omp-worktrees/branches"
        self.assertIn(f'workspaces = "{big_disk}"\n', self.copy.read_text())
        self.assertNotEqual(self.identity(self.copy), before[0])
        self.assertNotEqual(self.identity(self.render_record), before[1])
        sha = hashlib.sha256(REGISTRY_V1.encode()).hexdigest()
        self.assertIn(
            f"registry: knives-registry-render: wrote ~/.config/knives/repos.toml from knives/repos.toml (sha256 {sha[:12]})",
            [call.args[0] for call in logged.call_args_list],
        )
        written = (self.identity(self.copy), self.identity(self.render_record))
        self.assertEqual(self.run_follow(now=1_001_200.0), [])
        self.assertEqual((self.identity(self.copy), self.identity(self.render_record)), written)

    @unittest.skipIf(os.geteuid() == 0, "root can write a directory whatever its mode")
    def test_a_big_disk_directory_this_user_cannot_write_is_not_used(self) -> None:
        self.nvme_root = Path(self.tmp.name) / "nvme"
        os.environ["KNIVES_REGISTRY_NVME_ROOT"] = str(self.nvme_root)
        locked = self.nvme_root / self.home.name
        locked.mkdir(parents=True)
        locked.chmod(0o555)
        try:
            self.first_render()
            self.assert_copy_renders(REGISTRY_V1)
            self.assertIn(f'workspaces = "{self.home}/.worktrees/oh-my-pi"\n', self.copy.read_text())
        finally:
            locked.chmod(0o755)
        self.assertEqual(self.run_follow(now=1_000_600.0), [])
        self.assert_copy_renders(REGISTRY_V1)
        self.assertIn(f'workspaces = "{locked}/omp-worktrees/branches"\n', self.copy.read_text())

    def test_a_pull_that_changes_only_the_render_script_renders_again(self) -> None:
        self.first_render()
        before = (self.identity(self.copy), self.identity(self.render_record))
        script = self.upstream / "scripts/knives-registry-render"
        new = self.commit_upstream(
            "knives-registry-render: one more comment line",
            **{"scripts/knives-registry-render": script.read_text() + "# one more comment line\n"},
        )
        with unittest.mock.patch.object(FOLLOW, "log", wraps=FOLLOW.log) as logged:
            self.assertEqual(self.run_follow(now=1_000_600.0), [])
        self.assertEqual(self.head(), new)
        self.assertTrue(os.access(self.render_script(), os.X_OK))
        self.assert_copy_renders(REGISTRY_V1)
        self.assertEqual(self.identity(self.copy), before[0])
        self.assertNotEqual(self.identity(self.render_record), before[1])
        sha = hashlib.sha256(REGISTRY_V1.encode()).hexdigest()
        self.assertIn(
            f"registry: knives-registry-render: ~/.config/knives/repos.toml already held the render of"
            f" knives/repos.toml (sha256 {sha[:12]}); wrote nothing to it",
            [call.args[0] for call in logged.call_args_list],
        )
        written = (self.identity(self.copy), self.identity(self.render_record))
        with unittest.mock.patch.object(FOLLOW, "log", wraps=FOLLOW.log) as logged:
            self.assertEqual(self.run_follow(now=1_001_200.0), [])
        self.assertEqual((self.identity(self.copy), self.identity(self.render_record)), written)
        self.assertIn("~/.config/knives/repos.toml unchanged:", self.registry_status(logged))

    def test_a_pull_that_changes_another_file_leaves_a_hand_edited_copy_as_it_is(self) -> None:
        self.first_render()
        self.copy.write_text(self.rendered(REGISTRY_V1) + "# a hand edit\n")
        edited = (self.copy.read_text(), self.identity(self.copy))
        new = self.commit_upstream("change a tool", scripts__tool="v2\n")
        self.assertEqual(self.run_follow(now=1_000_600.0), [])
        self.assertEqual(self.head(), new)
        self.assertEqual((self.copy.read_text(), self.identity(self.copy)), edited)

    def test_a_pull_that_changes_the_registry_refuses_to_replace_a_hand_edited_copy(self) -> None:
        self.first_render()
        edited = self.rendered(REGISTRY_V1) + "# a hand edit\n"
        self.copy.write_text(edited)
        new = self.pull_registry_v2()
        messages = self.run_follow(now=1_000_600.0)
        self.assertEqual(self.head(), new, "the fast-forward went on")
        self.assertEqual(self.copy.read_text(), edited)
        self.assertEqual(len(messages), 1)
        self.assertIn("is on main, but a post-update step failed", messages[0].splitlines()[0])
        self.assertIn("KNIVES REGISTRY NOT WRITTEN", messages[0])
        self.assertIn("exited 3", messages[0])
        self.assertIn("edited by hand", messages[0])
        self.assertIn("\n    +# a hand edit\n", messages[0])
        self.assertIn("~/.config/knives/repos.toml keeps what it held.", messages[0])

    def test_the_first_run_of_this_code_at_head_renders_once_and_skips_the_tools_step(self) -> None:
        self.tools_passed()
        self.copy.parent.mkdir(parents=True)
        self.copy.write_text("# what install.sh wrote from an older knives/repos.toml\n")
        self.assertFalse(self.render_record.exists())
        self.assertEqual(self.run_follow(), [])
        self.assert_copy_renders(REGISTRY_V1)
        self.assertEqual(self.installs(), 0)
        written = (self.identity(self.copy), self.identity(self.render_record))
        self.assertEqual(self.run_follow(now=1_000_600.0), [])
        self.assertEqual((self.identity(self.copy), self.identity(self.render_record)), written)
        self.assertEqual(self.installs(), 0)

    @unittest.skipIf(os.geteuid() == 0, "root writes into a read-only directory")
    def test_a_render_that_cannot_write_stops_nothing_is_said_once_and_clears(self) -> None:
        self.first_render()
        old = self.copy.read_text()
        new = self.pull_registry_v2()
        knives = self.copy.parent
        knives.chmod(0o555)
        try:
            messages = self.run_follow(now=1_000_600.0)
        finally:
            knives.chmod(0o755)
        print(f"\n===== read-only ~/.config/knives: {len(messages)} message(s)", file=sys.stderr)
        for text in messages:
            print(text, file=sys.stderr)
        self.assertEqual(self.head(), new, "the fast-forward went on")
        self.assertEqual(self.installs(), 2, "the tools step ran after the fast-forward")
        self.assertEqual(self.copy.read_text(), old)
        self.assertEqual(len(messages), 1)
        self.assertIn("is on main, but a post-update step failed", messages[0].splitlines()[0])
        self.assertIn(
            "KNIVES REGISTRY NOT WRITTEN: `scripts/knives-registry-render --if-changed` in ~/.dotfiles exited 1:",
            messages[0],
        )
        failure = next((line for line in messages[0].splitlines() if "mktemp: failed to create file via template" in line), "")
        self.assertIn(f"{self.copy}.XXXXXX", failure)
        self.assertTrue(failure.endswith(": Permission denied"), failure)
        self.assertIn("~/.config/knives/repos.toml keeps what it held. The next run tries again.", messages[0])
        self.assertNotIn("TOOLS NOT INSTALLED", messages[0])
        self.assertIn(f"It fast-forwarded the checkout to {new[:12]} and changed nothing else:", messages[0])
        self.assertEqual(self.state_data()["last_outcome"], "registry")
        cleared = self.run_follow(now=1_001_200.0)
        self.assert_copy_renders(REGISTRY_V2)
        self.assertEqual(len(cleared), 1)
        self.assertIn("DOTFILES FOLLOWING MAIN AGAIN", cleared[0])
        self.assertIn("KNIVES REGISTRY NOT WRITTEN cleared", cleared[0])
        self.assertEqual(self.state_data()["last_outcome"], "ok")
        self.assertEqual(self.installs(), 2)

    def test_a_copy_that_is_a_directory_is_a_condition_and_nothing_goes_inside_it(self) -> None:
        self.copy.mkdir(parents=True)
        (self.copy / "kept.txt").write_text("a person's file\n")
        messages = self.run_follow()
        self.assertEqual(sorted(path.name for path in self.copy.iterdir()), ["kept.txt"])
        self.assertEqual(len(messages), 1)
        self.assertIn("is on main, but a post-update step failed", messages[0].splitlines()[0])
        self.assertIn("KNIVES REGISTRY NOT WRITTEN", messages[0])
        self.assertIn("cannot overwrite directory", messages[0])
        self.assertIn("~/.config/knives/repos.toml keeps what it held.", messages[0])
        self.assertFalse(self.render_record.exists())

    def test_a_copy_that_links_to_a_directory_is_replaced_by_the_render(self) -> None:
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir()
        self.copy.parent.mkdir(parents=True)
        self.copy.symlink_to(elsewhere)
        self.assertEqual(self.run_follow(), [])
        self.assertFalse(self.copy.is_symlink())
        self.assert_copy_renders(REGISTRY_V1)
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_the_footer_names_the_write_in_a_fast_forward_run(self) -> None:
        self.first_render()
        new = self.pull_registry_v2()
        os.environ["FAKE_MISE_RC"] = "1"
        messages = self.run_follow(now=1_000_600.0)
        self.assert_copy_renders(REGISTRY_V2)
        self.assertEqual(len(messages), 1)
        self.assertIn("TOOLS NOT INSTALLED", messages[0])
        self.assertIn(
            f"It fast-forwarded the checkout to {new[:12]}, wrote ~/.config/knives/repos.toml from knives/repos.toml"
            " and changed nothing else:",
            messages[0],
        )

    def test_the_footer_names_the_write_in_a_run_that_does_not_move(self) -> None:
        os.environ["FAKE_MISE_RC"] = "1"
        messages = self.run_follow()
        self.assert_copy_renders(REGISTRY_V1)
        self.assertEqual(len(messages), 1)
        self.assertIn("TOOLS NOT INSTALLED", messages[0])
        self.assertIn(
            "It changed nothing in the checkout and wrote ~/.config/knives/repos.toml from knives/repos.toml:",
            messages[0],
        )

    def other_checkout(self, **files: str) -> Path:
        """Harness.other_checkout, whose knives/repos.toml is REGISTRY_V2 unless FILES names it, while
        ~/.dotfiles and its origin hold REGISTRY_V1: a copy rendered from it would show."""
        return super().other_checkout(**{"knives/repos.toml": REGISTRY_V2, **files})

    def logged_main(self, *argv: str) -> list[str]:
        """The log lines of one run of main(), started with ARGV as the unit starts it, but on this
        case's state."""
        args = ["dotfiles-follow", "--state", str(self.state), *argv]
        with unittest.mock.patch.object(sys, "argv", args), unittest.mock.patch.object(FOLLOW, "log", wraps=FOLLOW.log) as logged:
            self.assertEqual(FOLLOW.main(), 0)
        return [call.args[0] for call in logged.call_args_list]

    def test_a_checkout_that_is_not_home_dotfiles_writes_no_copy(self) -> None:
        other = self.other_checkout()
        skipped = f"registry: {other} is not ~/.dotfiles; knives registry copy not written"
        with self.subTest(copy="none yet"):
            lines = self.logged_run(1_000_000.0, repo=other)
            self.assertFalse(self.copy.exists(), lines)
            self.assertIn(skipped, lines)
        self.assertEqual(self.run_follow(now=1_000_300.0), [])
        self.assert_copy_renders(REGISTRY_V1)
        written = (self.copy.read_text(), self.identity(self.copy), self.identity(self.render_record))
        with self.subTest(copy="written by ~/.dotfiles", named="--repo"):
            lines = self.logged_run(1_000_600.0, repo=other)
            self.assertEqual((self.copy.read_text(), self.identity(self.copy), self.identity(self.render_record)), written)
            self.assertIn(skipped, lines)
        with self.subTest(copy="written by ~/.dotfiles", named="DOTFILES_DIR"):
            with unittest.mock.patch.dict(os.environ, {"DOTFILES_DIR": str(other)}):
                lines = self.logged_main()
            self.assertEqual((self.copy.read_text(), self.identity(self.copy), self.identity(self.render_record)), written)
            self.assertIn(skipped, lines)
        with self.subTest(home="no ~/.dotfiles"):
            bare = Path(self.tmp.name) / "bare-home"
            bare.mkdir()
            with unittest.mock.patch.dict(os.environ, {"HOME": str(bare)}):
                lines = self.logged_run(1_001_200.0, repo=other)
            self.assertFalse((bare / REGISTRY_COPY).exists(), lines)
            self.assertIn(skipped, lines)

    def test_home_dotfiles_writes_a_stale_copy_by_any_spelling_of_its_path(self) -> None:
        self.first_render()
        sha = hashlib.sha256(REGISTRY_V1.encode()).hexdigest()
        wrote = f"registry: knives-registry-render: wrote ~/.config/knives/repos.toml from knives/repos.toml (sha256 {sha[:12]})"

        def writes(*argv: str) -> None:
            self.copy.write_text("# stale\n")
            self.render_record.unlink(missing_ok=True)
            stale = self.identity(self.copy)
            lines = self.logged_main(*argv)
            self.assertIn(wrote, lines)
            self.assertFalse([line for line in lines if "knives registry copy not written" in line], lines)
            self.assert_copy_renders(REGISTRY_V1)
            self.assertNotEqual(self.identity(self.copy), stale)

        spelled = f"{self.home}/../{self.home.name}/.dotfiles"
        for argv in ((), ("--repo", str(self.repo)), ("--repo", spelled), ("--repo", f"{self.home}//.dotfiles/")):
            with self.subTest(argv=argv):
                writes(*argv)
        real = Path(self.tmp.name) / "real-dotfiles"
        self.repo.rename(real)
        self.repo.symlink_to(real)
        for named in (real, self.repo):
            with self.subTest(symlinked_home_dotfiles=str(named)):
                writes("--repo", str(named))

    @unittest.skipIf(os.geteuid() == 0, "root writes into a read-only directory")
    def test_another_checkout_leaves_an_open_registry_condition_open(self) -> None:
        self.first_render()
        self.pull_registry_v2()
        knives = self.copy.parent
        knives.chmod(0o555)
        try:
            opened = self.run_follow(now=1_000_600.0)
        finally:
            knives.chmod(0o755)
        self.assertEqual(len(opened), 1)
        self.assertIn(
            "KNIVES REGISTRY NOT WRITTEN: `scripts/knives-registry-render --if-changed` in ~/.dotfiles exited 1:",
            opened[0],
        )
        incident = self.state_data()["incidents"]["registry"]
        held = (self.copy.read_text(), self.identity(self.copy), self.identity(self.render_record))
        other = self.other_checkout(**{"knives/repos.toml": REGISTRY_V1})
        with self.subTest(run="another checkout"):
            lines = self.logged_run(1_001_200.0, repo=other)
            self.assertIn(f"registry: {other} is not ~/.dotfiles; knives registry copy not written", lines)
            self.assertEqual(self.state_data()["incidents"].get("registry"), incident)
            self.assertEqual((self.copy.read_text(), self.identity(self.copy), self.identity(self.render_record)), held)
        with self.subTest(run="~/.dotfiles, the control"):
            cleared = self.run_follow(now=1_001_800.0)
            self.assertEqual(len(cleared), 1, cleared)
            self.assertIn("KNIVES REGISTRY NOT WRITTEN cleared", cleared[0])
            self.assertNotIn("registry", self.state_data()["incidents"])
            self.assert_copy_renders(REGISTRY_V2)

    def test_a_home_dotfiles_symlinked_out_of_home_keeps_secrets_env_moves_and_renders(self) -> None:
        registries = iter((REGISTRY_V2, REGISTRY_V1, REGISTRY_V2))

        def moves_and_renders(repo: Path, now: float) -> None:
            source = next(registries)
            new = self.commit_upstream("knives: another registry", **{"knives/repos.toml": source})
            with unittest.mock.patch.object(FOLLOW, "log", wraps=FOLLOW.log) as logged:
                messages = self.run_follow(now=now, repo=repo)
            lines = [call.args[0] for call in logged.call_args_list]
            self.assertEqual(messages, [])
            self.assertEqual(self.head(), new)
            self.assertTrue([line for line in lines if "; kept: secrets.env;" in line], lines)
            self.assertEqual((repo / "secrets.env").read_text(), "COMMITTED=1\nWORKING_COPY=1\n")
            self.assert_copy_renders(source)

        with self.subTest(home_dotfiles="plain"):
            moves_and_renders(self.repo, 1_000_000.0)
        real = Path(self.tmp.name) / "real-dotfiles"
        self.repo.rename(real)
        self.repo.symlink_to(real)
        with self.subTest(home_dotfiles="a symlink out of HOME", named="~/.dotfiles"):
            moves_and_renders(self.repo, 1_000_600.0)
        with self.subTest(home_dotfiles="a symlink out of HOME", named="its real path"):
            moves_and_renders(real, 1_001_200.0)


RECORDING_OMP = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
repo = Path(__file__).resolve().parents[1]
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write("omp " + " ".join(sys.argv[1:]) + " in " + str(repo) + "\\n")
if sys.argv[1:] == ["plugin", "marketplace", "update", "example-skills"]:
    cached = repo / "omp/plugins/cache/marketplaces/example-skills"
    plugin = cached / "example-plugin"
    manifest = plugin / ".claude-plugin/plugin.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"name": "example-plugin", "version": "2.0.0"}))
    skill = plugin / "skills/example/SKILL.md"
    skill.parent.mkdir(parents=True, exist_ok=True)
    skill.write_text("Synthetic example-plugin skill\\n")
    (cached / "marketplace.json").write_text(json.dumps({
        "name": "example-skills",
        "plugins": [{"name": "example-plugin", "source": "./example-plugin", "version": "2.0.0"}],
    }))
if sys.argv[1:3] == ["plugin", "upgrade"]:
    plugins = repo / "omp/plugins"
    want = json.loads((plugins / "omp-plugins.lock.json").read_text())["plugins"][sys.argv[3].rpartition("@")[0]]
    installed = json.loads((plugins / "installed_plugins.json").read_text())
    installed["plugins"][sys.argv[3]][0]["version"] = want["version"]
    (plugins / "installed_plugins.json").write_text(json.dumps(installed))
"""
MATRIX_LOCK = json.dumps({"plugins": {"example-plugin": {"version": "2.0.0"}}}) + "\n"
MATRIX_INSTALLED = json.dumps({"plugins": {"example-plugin@example-skills": [{"version": "1.0.0"}]}})


class OneRule(RegistryCopy, Harness):
    """The one rule for a run of a checkout other than ~/.dotfiles (dotfiles-follow's docstring), as
    one table. Its rows are ~/.dotfiles and another checkout, each on its own state file and on
    DEFAULT_STATE named by --state (through `..`, since the rule compares resolved paths). Each
    cell is what the row's runs of main() did:
      A: whether a run wrote the knives registry copy, linked the omp rules or called shims/omp;
      B: which of UNCOMMITTED CHANGES (a git-mode kind) and TOOLS NOT INSTALLED its reports opened
         and cleared, which it logged as not recorded, whether the state file it uses recorded its
         tools_ok_head and last_run, whether that file kept its bytes through every run of the row's
         checkout, which of ~/.dotfiles's conditions, open through those runs, its own next pass
         cleared, and how many of two runs at one HEAD ran the tools step after the checkout's own
         pass and then after ~/.dotfiles's pass there.
    The other checkout is a clone at ~/.dotfiles' HEAD, so ~/.dotfiles's pass is a pass at its HEAD.
    Each row has a DEFAULT_STATE of its own and starts with the plugin below its lock entry."""

    maxDiff = None

    HOME = {
        "A: registry copy written": True,
        "A: omp rules linked": True,
        "A: shims/omp called": True,
        "B: opened": ["dirty", "tools"],
        "B: cleared": ["dirty", "tools"],
        "B: logged as not recorded": [],
        "B: tools_ok_head recorded": True,
        "B: last_run recorded": True,
        "B: state file kept its bytes": False,
        "B: ~/.dotfiles's open conditions its next pass cleared": [],
        "B: tools-step runs after its own pass, then after ~/.dotfiles's": (0, 0),
    }
    OTHER = {
        **HOME,
        "A: registry copy written": False,
        "A: omp rules linked": False,
        "A: shims/omp called": False,
    }
    TABLE = (
        ("~/.dotfiles", "its own state file", HOME),
        ("~/.dotfiles", "DEFAULT_STATE by --state", HOME),
        ("another checkout", "its own state file", OTHER),
        ("another checkout", "DEFAULT_STATE by --state", {
            **OTHER,
            "B: opened": [],
            "B: cleared": [],
            "B: logged as not recorded": ["dirty", "tools"],
            "B: tools_ok_head recorded": False,
            "B: last_run recorded": False,
            "B: state file kept its bytes": True,
            "B: ~/.dotfiles's open conditions its next pass cleared": ["dirty", "tools"],
            "B: tools-step runs after its own pass, then after ~/.dotfiles's": (2, 0),
        }),
    )

    def setUp(self) -> None:
        super().setUp()
        add_registry_render(self.upstream)
        omp = self.upstream / "shims/omp"
        omp.parent.mkdir()
        omp.write_text(RECORDING_OMP)
        omp.chmod(0o755)
        ignored = (self.upstream / ".gitignore").read_text()
        self.commit_upstream("the one rule's fixtures", **{
            "knives/repos.toml": REGISTRY_V1,
            "scripts/omp-link-rules": RECORDING_LINKER,
            "omp/plugins/omp-plugins.lock.json": MATRIX_LOCK,
            ".gitignore": ignored + "omp/plugins/installed_plugins.json\nomp/plugins/cache/\n",
        })
        self.sh("git", "pull", "-q", "--ff-only", cwd=self.repo)
        self.other = Path(self.tmp.name) / "other"
        self.sh("git", "clone", "-q", str(self.origin), str(self.other))

    def fake_lines(self) -> list[str]:
        return self.fake_log.read_text().splitlines() if self.fake_log.exists() else []

    def main_run(self, repo: Path, state: Path | None, now: float) -> tuple[list[str], list[str]]:
        """One run of main() for REPO at NOW, by --state STATE (no --state when None): (its
        reports, its log lines)."""
        argv = ["dotfiles-follow", "--repo", str(repo)]
        if state is not None:
            argv += ["--state", str(state)]
        reports: list[str] = []
        run_once = FOLLOW.run_once

        def recorded(options: argparse.Namespace) -> list[str]:
            reports.extend(run_once(options))
            return reports

        with (
            unittest.mock.patch.object(sys, "argv", argv),
            unittest.mock.patch.object(FOLLOW.time, "time", lambda: now),
            unittest.mock.patch.object(FOLLOW, "run_once", recorded),
            unittest.mock.patch.object(FOLLOW, "log", wraps=FOLLOW.log) as logged,
        ):
            self.assertEqual(FOLLOW.main(), 0)
        return reports, [call.args[0] for call in logged.call_args_list]

    def row(self, k: int, checkout: str, state_file: str) -> dict:
        """The cells of one row: the runs of its checkout (and, where it shares ~/.dotfiles's file,
        of ~/.dotfiles), each five minutes apart."""
        home_file = Path(self.tmp.name) / f"row-{k}" / "dotfiles-follow" / "state.json"
        repo = self.repo if checkout == "~/.dotfiles" else self.other
        named = home_file.parent / ".." / home_file.parent.name / home_file.name if state_file.endswith("--state") else None
        clock = iter(1_000_000.0 + 100_000 * k + 300 * step for step in range(100))
        opened, cleared, not_recorded, installs, kept = set(), set(), set(), [], []
        cells = {"A: registry copy written": False, "A: omp rules linked": False, "A: shims/omp called": False}
        for checkout_path in (self.repo, self.other):
            (checkout_path / "omp/plugins/installed_plugins.json").write_text(MATRIX_INSTALLED)

        def stray(path: Path, dirty: bool) -> None:
            if dirty:
                (path / "stray").write_text("an uncommitted file\n")
            else:
                (path / "stray").unlink(missing_ok=True)

        def checkout_run(dirty: bool = False, mise: str = "0") -> float:
            """One run of the row's checkout; returns its time."""
            stray(repo, dirty)
            os.environ["FAKE_MISE_RC"] = mise
            self.copy.unlink(missing_ok=True)
            self.render_record.unlink(missing_ok=True)
            logged = len(self.fake_lines())
            before = used.read_bytes() if used.exists() else None
            now = next(clock)
            reports, lines = self.main_run(repo, named, now)
            kept.append((before is not None, before == (used.read_bytes() if used.exists() else None)))
            new = self.fake_lines()[logged:]
            installs.append(new.count("install"))
            cells["A: registry copy written"] |= self.copy.exists()
            cells["A: omp rules linked"] |= f"link {repo}" in new
            cells["A: shims/omp called"] |= any(line.startswith("omp ") and line.endswith(f" in {repo.resolve()}") for line in new)
            for kind in ("dirty", "tools"):
                headline = FOLLOW.HEADLINE[kind]
                if any(f"{headline}: " in report for report in reports):
                    opened.add(kind)
                if any(f"{headline} cleared" in report for report in reports):
                    cleared.add(kind)
                if any(line.startswith("not recorded: ") and f"This run found {headline}: " in line for line in lines):
                    not_recorded.add(kind)
            return now

        def home_run(dirty: bool = False, mise: str = "0") -> list[str]:
            """One run of ~/.dotfiles on its own file, DEFAULT_STATE; returns its reports."""
            stray(self.repo, dirty)
            os.environ["FAKE_MISE_RC"] = mise
            return self.main_run(self.repo, None, next(clock))[0]

        def recorded(path: Path) -> dict:
            return json.loads(path.read_text()) if path.exists() else {}

        with unittest.mock.patch.object(FOLLOW, "DEFAULT_STATE", home_file):
            used = home_file if named else FOLLOW.default_state(repo)
            checkout_run(mise="1")
            checkout_run(dirty=True)
            checkout_run(mise="1")
            if repo != self.repo and named:
                home_run(mise="1")
                home_run(dirty=True)
                self.assertEqual(sorted(recorded(home_file)["incidents"]), ["dirty", "tools"])
            passed = checkout_run()
            data = recorded(used)
            checkout_run()
            checkout_run()
            home_cleared = set()
            if recorded(home_file).get("tools_ok_head") != self.head():
                for report in home_run():
                    home_cleared |= {kind for kind in ("dirty", "tools") if f"{FOLLOW.HEADLINE[kind]} cleared" in report}
            self.assertEqual(recorded(home_file).get("tools_ok_head"), self.head())
            checkout_run()
            checkout_run()
        stray(self.repo, False)
        return {
            **cells,
            "B: opened": sorted(opened),
            "B: cleared": sorted(cleared),
            "B: logged as not recorded": sorted(not_recorded),
            "B: tools_ok_head recorded": data.get("tools_ok_head") == self.head(),
            "B: last_run recorded": data.get("last_run") == passed,
            "B: state file kept its bytes": all(same for _, same in kept) and any(existed for existed, _ in kept),
            "B: ~/.dotfiles's open conditions its next pass cleared": sorted(home_cleared),
            "B: tools-step runs after its own pass, then after ~/.dotfiles's": (sum(installs[4:6]), sum(installs[6:8])),
        }

    def test_the_one_rule(self) -> None:
        for k, (checkout, state_file, want) in enumerate(self.TABLE):
            with self.subTest(checkout=checkout, state_file=state_file):
                got = self.row(k, checkout, state_file)
                print(f"\n===== {checkout} on {state_file}:", file=sys.stderr)
                for cell, value in got.items():
                    print(f"  {cell}: {value}", file=sys.stderr)
                self.assertEqual(got, want)

    @unittest.skipIf(os.geteuid() == 0, "root writes into a read-only directory")
    def test_another_checkout_on_a_shared_state_file_leaves_the_registry_condition_open(self) -> None:
        shared = Path(self.tmp.name) / "shared" / "state.json"
        self.assertNotEqual(shared.resolve(), FOLLOW.DEFAULT_STATE.resolve())
        headline = FOLLOW.HEADLINE["registry"]
        self.assertEqual(self.main_run(self.repo, shared, 1_000_000.0)[0], [])
        self.assert_copy_renders(REGISTRY_V1)
        self.commit_upstream("knives: a new oh-my-pi release branch", **{"knives/repos.toml": REGISTRY_V2})
        knives = self.copy.parent
        knives.chmod(0o555)
        try:
            opened, _ = self.main_run(self.repo, shared, 1_000_300.0)
        finally:
            knives.chmod(0o755)
        self.assertEqual(len(opened), 1, opened)
        self.assertIn(f"{headline}: `scripts/knives-registry-render --if-changed` in ~/.dotfiles exited 1:", opened[0])
        incident = json.loads(shared.read_text())["incidents"]["registry"]
        with self.subTest(run="another checkout, on the shared file"):
            reports, lines = self.main_run(self.other, shared, 1_000_600.0)
            data = json.loads(shared.read_text())
            self.assertEqual(data["last_run"], 1_000_600.0)
            self.assertIn(f"registry: {self.other} is not ~/.dotfiles; knives registry copy not written", lines)
            self.assertEqual(reports, [])
            self.assertEqual(data["incidents"].get("registry"), incident)
        with self.subTest(run="~/.dotfiles renders, the control"):
            cleared, _ = self.main_run(self.repo, shared, 1_000_900.0)
            self.assertEqual(len(cleared), 1, cleared)
            self.assertIn(f"{headline} cleared", cleared[0])
            self.assertNotIn("registry", json.loads(shared.read_text())["incidents"])
            self.assert_copy_renders(REGISTRY_V2)


class SendsNothing(Harness):
    """dotfiles-follow sends no alert and no message: a run that opens a
    condition, started as each unit starts it, makes no request to an Envoy listener, and its report
    is in its own output, which journald keeps."""

    UNITS = (
        ("devbox/dotfiles-follow.service", [], {"BOX_HEALTH_OWNER": "01a18385-f8c8-74a9-b6ff-694fb5fe87a7"}),
        ("oryx's loaded drop-in", ["--no-hook-sweep"], {}),
    )

    def test_a_refusal_reaches_no_envoy_listener(self) -> None:
        requests: list[str] = []

        class Listener(http.server.BaseHTTPRequestHandler):
            def answer(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                requests.append(f"{self.command} {self.path} {self.rfile.read(length).decode(errors='replace')}")
                body = b"{}"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_PUT = answer

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Listener)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.commit_upstream("change a tool", scripts__tool="v2\n")
        (self.repo / "scripts/tool").write_text("edited here\n")
        driver = "from scripts.tests.test_dotfiles_follow import FOLLOW; raise SystemExit(FOLLOW.main())"
        for unit, argv, routes in self.UNITS:
            with self.subTest(unit=unit):
                requests.clear()
                state = self.state.with_name(f"state-{len(argv)}.json")
                env = {
                    **os.environ,
                    "ENVOY_URL": f"http://127.0.0.1:{server.server_address[1]}",
                    "ENVOY_TOKEN": "test-token",
                    "PYTHONPATH": str(DOTFILES),
                    **routes,
                }
                run = subprocess.run(
                    [sys.executable, "-c", driver, "--repo", str(self.repo), "--state", str(state), *argv],
                    cwd=DOTFILES, env=env, capture_output=True, text=True, timeout=300,
                )
                output = run.stdout + run.stderr
                print(f"\n===== {unit}: the run's output, as journald keeps it:\n{output}", file=sys.stderr)
                self.assertEqual(run.returncode, 0, output)
                self.assertIn("dirty", json.loads(state.read_text())["incidents"])
                self.assertEqual(requests, [], "dotfiles-follow sent a request to Envoy")
                self.assertIn("DOTFILES NOT FOLLOWING MAIN", run.stdout)
                self.assertIn("UNCOMMITTED CHANGES", run.stdout)


if __name__ == "__main__":
    unittest.main()
