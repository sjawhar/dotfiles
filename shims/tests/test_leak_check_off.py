#!/usr/bin/env python3
"""The switch in scripts/leak-check.sh (dispatch://INFRA-3905) turns every leak check this
repository runs off, and one value turns them all back on.

Each case runs the real program: the pre-push hook for a push to the guarded repository, and
shims/gh with its private-names helper. The planted
secret is built here at run time, so no file of this repository holds a token-shaped string.

Three environments per check: the committed default (no DOTFILES_LEAK_CHECK at all), the value
`off`, and the value `on`. The `on` case is the control: it must refuse the same call, so a pass of
the other two means the switch decided and not a broken fixture."""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import override

from bounded_launch import ROOT, BoundedTestCase, write_executable
from test_jj_lock_shim import real_binary

# The leak-check SURFACE, and the five searches that derive it. Six review rounds each found a
# program the round before had not listed, so the list below is not remembered: the case in
# TheSurfaceIsDerived re-runs these searches over the committed tree and fails when what they
# find differs from what is declared, by either a file nobody declared or a declaration for a
# file that left. Regenerate it with:
#   git grep -l -E '<PRINTS>|<NAMES>|<EXECS>|<REGISTERS>|<CARRIES>' -- . ':!*/tests/*' ':!tests/*'
PRINTS = r"leak check (off|on)[^\"']*INFRA-3905"      # can print either notice line
NAMES = r"public-leak-check|PUBLIC_LEAK_CHECK|gitleaks|pre-push\.base"   # names a checker
EXECS = r"private-names-pre-push|private-names-hook"  # execs a leak-check entrypoint
# Names a file already in the set, which is how a configuration edge reaches one: ~/.gitconfig
# names no checker and execs nothing, and git reads it to register the pre-push dispatcher
# (sol-6-2 review of #920 at 1f8e635b, which found that edge missing).
REGISTERS = (r"private-names\.gitconfig|gh-private-names|leak-check\.sh"
             r"|pre-push-with-private-names")
CARRIES = r"DOTFILES_LEAK_CHECK|dotfiles_leak_check"  # reads or exports the switch
# Where the closure stops and what it cannot see. EXECS and REGISTERS are the transitive steps:
# the entrypoints they name ARE the push-time checker, or register it, so a file that reaches
# one can cause a check. Both are taken one degree, deliberately. Two measurements of the
# alternative, on 2026-12-25: following every member's basename reaches 615 of the 1,102
# committed files in six rounds by the probe used here (a basename after a slash, a quote or a
# space, following only members that are programs), and 702 to 761 by a reviewer's variants,
# because names like `gh` and `git` are everywhere. A list that size asserts nothing. The 103
# files that invoke `gh` as a command, scripts/dotfiles-publish among them, are CALLERS of a
# member rather than members: each reaches shims/gh, which is where the rule lives. Outside the
# reach of all five: a program invoked under a name built at run time, and every file outside
# this repository, of which /opt/legion/githooks/pre-push.base, the hook Legion's base image
# installs, runs Legion's own guard.
# Each file below carries the rule it must follow and the cases that hold it to it. "no test"
# names a gap rather than leaving it silent.
SURFACE: dict[str, str] = {
    "scripts/leak-check.sh":
        "decides and says, runs no checker: TheOnePlaceThatDecides",
    "shims/gh":
        "execs the private-names helper, which asks the switch; asks nothing itself: GhOff",
    "scripts/gh-private-names":
        "asks the switch file for both the decision and the line, runs gitleaks: "
        + "LeakCheckSwitch, ThePythonReaderAsksTheOnePlace",
    "scripts/private-names-pre-push":
        "asks on the off path, runs gitleaks: PushOff, NoSwitchFileKeepsTheCheck",
    "shims/git":
        "asks the hook which destinations are guarded, then asks the switch: OldGitPushOff, "
        + "OldGitUnguardedPush, OldGitHookStillRuns, NoSwitchFileKeepsTheOldGitRefusal",
    "agentbox/pre-push-with-private-names":
        "asks the switch, runs the baked hooks: ImageWrapperOff, "
        + "scripts/tests/test_agentbox_image_wrapper.py",
    "scripts/private-names-hook":
        "dispatches to whichever pre-push copy scans; says nothing and decides nothing: covered "
        + "through PushOff, which reaches the hook the way ~/.gitconfig registers it",
    "private-names.gitconfig":
        "registers that dispatcher as git's pre-push hook; runs no checker itself: covered "
        + "through PushOff, whose fixture includes this file",
    "agentbox/Dockerfile":
        "installs the switch beside the baked hook, and empties the pod image's PUBLIC_LEAK_CHECK: "
        + "scripts/tests/test_agentbox_image_wrapper.py",
    "scripts/agentbox":
        "exports the setting into a box and hashes the files into the image tag; never prints, "
        + "never checks: test_agentbox_image_wrapper.py for the tag, no case of its own for the "
        + "export",
    ".gitconfig":
        "includes private-names.gitconfig, which is how git comes to run the dispatcher at all; "
        + "names no checker and execs nothing, it POINTS AT one, which is why the fourth search "
        + "exists: through PushOff, whose fixture gives the person this very file as ~/.gitconfig",
    "installers/git.sh":
        "installs the git release the configured hook needs; runs no checker: no test",
    "scripts/agent-session":
        "exports the setting into a session; never prints, never checks: no test",
    "agentbox/mounts":
        "mounts no checker and no pointer file into a box: no test",
    "mise.toml":
        "pins the gitleaks the hook requires; runs nothing: no test",
    ".github/workflows/shims-tests.yml":
        "installs that gitleaks for CI; runs nothing of its own: no test",
    "README.md":
        "documentation: no test",
    "agentbox/README.md":
        "documentation: no test",
}

# A token-shaped string, built here, and a rules file that matches it: what a check would find.
FAKE_TOKEN = "gh" + "p_" + "A" * 36
RULES = '[[rules]]\nid = "fixture-token"\nregex = "gh[ps]_[A-Za-z0-9]{36}"\n'
NOTE = "leak check off (INFRA-3905)"
SESSION = "01a0fa64-b3a5-7415-b143-c2a338b5da8b"
SETTINGS: tuple[dict[str, str], dict[str, str]] = ({}, {"DOTFILES_LEAK_CHECK": "off"})
# `dotfiles_leak_check_say`, run by /bin/sh as the hook wrapper an image bakes runs it. The standard
# output is the marker as a CHILD process sees it, so a marker this sets and does not export fails
# the case.
SAY = """. "$1"
dotfiles_leak_check_say
sh -c 'printf "%s" "${DOTFILES_LEAK_CHECK_NOTED:-no}"'
"""


def committed_default() -> str:
    """The value scripts/leak-check.sh ships, read as a shell reads it."""
    shell = subprocess.run(
        ["bash", "-c", '. "$1"; printf "%s" "$DOTFILES_LEAK_CHECK_DEFAULT"', "_",
         str(ROOT / "scripts" / "leak-check.sh")],
        capture_output=True, text=True, check=True, timeout=60)
    return shell.stdout


def notes(said: str) -> list[str]:
    return [line for line in said.splitlines() if line == NOTE]


def mirror_without_the_switch(destination: Path) -> Path:
    """A checkout holding every file of this one by name, except scripts/leak-check.sh. That is
    the state the deleted copies of the notice existed for: a program run from a tree older than
    the switch, or from outside any checkout. shims/git and shims/gh are copies, since each
    resolves a symbolic link of its own path back to the checkout it was copied from."""
    destination.mkdir(parents=True)
    for entry in ROOT.iterdir():
        if entry.name not in ("scripts", "shims"):
            (destination / entry.name).symlink_to(entry, target_is_directory=entry.is_dir())
            continue
        (destination / entry.name).mkdir()
        for member in (ROOT / entry.name).iterdir():
            if member.name == "leak-check.sh":
                continue
            target = destination / entry.name / member.name
            if entry.name == "shims" and member.name in ("git", "gh"):
                _ = shutil.copyfile(member, target)
                target.chmod(0o755)
            else:
                target.symlink_to(member, target_is_directory=member.is_dir())
    return destination


class LeakCheckSwitch(BoundedTestCase):
    def test_the_committed_default_is_a_word_the_switch_knows(self) -> None:
        self.assertIn(committed_default(), ("on", "off"))

    def tree_with(self, value: str) -> Path:
        """A copy of the Python reader of the switch, beside a switch file whose committed value
        is VALUE."""
        tree = self.root / f"tree-{value}" / "scripts"
        tree.mkdir(parents=True)
        _ = write_executable(tree / "gh-private-names",
                             (ROOT / "scripts" / "gh-private-names").read_text(encoding="utf-8"))
        switch = (ROOT / "scripts" / "leak-check.sh").read_text(encoding="utf-8")
        old = f"DOTFILES_LEAK_CHECK_DEFAULT={committed_default()}"
        self.assertIn(old, switch)
        _ = (tree / "leak-check.sh").write_text(
            switch.replace(old, f"DOTFILES_LEAK_CHECK_DEFAULT={value}"), encoding="utf-8")
        return tree

    def ran(self, command: list[str], environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
        """COMMAND run with ENVIRONMENT and nothing else, as a person's shell would run it."""
        return self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
            command, cwd=self.root, env=environment, text=True)

    def test_the_python_reader_acts_on_the_committed_value(self) -> None:
        # scripts/gh-private-names is Python and asks the shell file the other programs source.
        # Comparing READINGS would pass with the program ignoring the value, so each case runs the
        # program at each value and checks what it DOES (proxy question of the sol-6-2 review of
        # #920).
        calls = self.root / "calls"
        gh = write_executable(self.root / "bin" / "gh",
                              '#!/bin/bash\nprintf "%s\\0" "$@" >> "$CALLS"\nexit 0\n')
        self.private_home()
        environment = {"PATH": os.defpath, "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.xdg),
                       "TMPDIR": str(self.tmpdir), "CALLS": str(calls),
                       # The write the Python check scans is one to the repository it guards.
                       "GH_REPO": "cybermonklabs/legion"}
        for value in ("off", "on"):
            with self.subTest(committed=value):
                calls.unlink(missing_ok=True)
                tree = self.tree_with(value)
                write = ["pr", "comment", "17", "--body", FAKE_TOKEN]
                python = self.ran([str(tree / "gh-private-names"), "1", str(gh), *write], environment)
                if value == "off":
                    # It lets the call through, says the one line, and does not scan.
                    self.assertEqual(python.returncode, 0, python.stderr)
                    self.assertEqual(notes(python.stderr), [NOTE], python.stderr)
                    self.assertEqual(calls.read_bytes().split(b"\0")[:-1],
                                     [word.encode() for word in write])
                else:
                    # It runs its check again and stops the write before gh. Its reason depends on
                    # what this fixture's PATH holds, so the case tests that it refused and sent
                    # nothing.
                    self.assertNotEqual(python.returncode, 0, python.stderr)
                    self.assertEqual(notes(python.stderr), [], python.stderr)
                    self.assertIn("Nothing was sent.", python.stderr)
                    self.assertFalse(calls.exists(), "gh ran although the check refused the call")

    def test_a_python_copy_with_no_switch_beside_it_keeps_the_check(self) -> None:
        # The Python reader's own no-switch state. The shell programs keep the check where
        # they find no scripts/leak-check.sh, and a caller's DOTFILES_LEAK_CHECK does not stand in
        # for one: a copy that trusted the environment alone would skip its scan on a machine
        # where nothing could tell it the switch had moved, and would print the shell's complaint
        # about the file it could not source.
        alone = self.root / "alone"
        alone.mkdir()
        _ = write_executable(alone / "gh-private-names",
                             (ROOT / "scripts" / "gh-private-names").read_text(encoding="utf-8"))
        self.assertFalse((alone / "leak-check.sh").exists(), "the fixture put a switch beside it")
        calls = self.root / "calls"
        gh = write_executable(self.root / "bin" / "gh",
                              '#!/bin/bash\nprintf "%s\\0" "$@" >> "$CALLS"\nexit 0\n')
        self.private_home()
        write = ["pr", "comment", "17", "--body", FAKE_TOKEN]
        ran = self.ran([str(alone / "gh-private-names"), "1", str(gh), *write],
                       {"PATH": os.defpath, "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.xdg),
                        "TMPDIR": str(self.tmpdir), "CALLS": str(calls),
                        "GH_REPO": "cybermonklabs/legion", "DOTFILES_LEAK_CHECK": "off"})
        self.assertNotEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual(notes(ran.stderr), [], ran.stderr)
        self.assertIn("Nothing was sent.", ran.stderr)
        self.assertFalse(calls.exists(), "gh ran although no switch file said the check was off")


class ThePythonReaderAsksTheOnePlace(BoundedTestCase):
    """scripts/gh-private-names does not decide for itself and holds no copy of the line: it asks
    scripts/leak-check.sh, in a shell, both whether the check is off and what to say. Two defects
    this closes (sol-6-2 review of #920 at a87699f9): a value the shell reads as off and a regex
    in the Python did not (a quoted committed default), and a shell found by name on a PATH that a
    caller had stripped, which turned a notice into a refused call."""

    def helper_with(self, switch_text: str | None) -> tuple[Path, Path]:
        tree = self.root / f"py-{id(switch_text)}-{len(list(self.root.iterdir()))}"
        tree.mkdir()
        helper = write_executable(tree / "gh-private-names",
                                  (ROOT / "scripts" / "gh-private-names").read_text(encoding="utf-8"))
        if switch_text is not None:
            _ = (tree / "leak-check.sh").write_text(switch_text, encoding="utf-8")
        gh = write_executable(self.root / "bin" / "gh",
                              '#!/bin/bash\nprintf "%s\\0" "$@" >> "$CALLS"\nexit 0\n')
        return helper, gh

    def run_helper(self, helper: Path, gh: Path, path: str, **env: str) -> subprocess.CompletedProcess[str]:
        self.private_home()
        calls = self.root / "calls"
        calls.unlink(missing_ok=True)
        ran: subprocess.CompletedProcess[str] = self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
            [str(helper), "1", str(gh), "pr", "comment", "17", "--body", FAKE_TOKEN], cwd=self.root,
            text=True, env={"PATH": path, "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.xdg),
                            "TMPDIR": str(self.tmpdir), "CALLS": str(calls),
                            "GH_REPO": "cybermonklabs/legion", **env})
        return ran

    def test_a_quoted_committed_default_is_read_as_the_shell_reads_it(self) -> None:
        # DOTFILES_LEAK_CHECK_DEFAULT="off": the shell sources it and sees off, so the check is
        # off and gh is reached. A Python regex that captured `"off"` with the quotes would
        # compare it to `off`, decide the check was on, and refuse the write: the two readers must
        # not disagree.
        switch = (ROOT / "scripts" / "leak-check.sh").read_text(encoding="utf-8")
        quoted = switch.replace(f"DOTFILES_LEAK_CHECK_DEFAULT={committed_default()}",
                                'DOTFILES_LEAK_CHECK_DEFAULT="off"')
        self.assertIn('DOTFILES_LEAK_CHECK_DEFAULT="off"', quoted)
        helper, gh = self.helper_with(quoted)
        calls = self.root / "calls"
        ran = self.run_helper(helper, gh, os.defpath)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual(notes(ran.stderr), [NOTE], ran.stderr)
        self.assertEqual(calls.read_bytes().split(b"\0")[:-1],
                         [b"pr", b"comment", b"17", b"--body", FAKE_TOKEN.encode()])

    def test_the_off_path_needs_no_shell_on_the_callers_path(self) -> None:
        # A caller may strip PATH to directories that hold no `sh` (the gh wrapper-loop tests do).
        # The ask runs /bin/sh by absolute path, so the off path still hands the call to gh rather
        # than raising and turning a notice into a refusal.
        switch = (ROOT / "scripts" / "leak-check.sh").read_text(encoding="utf-8")
        helper, gh = self.helper_with(switch)
        bare = str(gh.parent)
        self.assertIsNone(shutil.which("sh", path=bare), "the fixture's PATH holds an sh")
        calls = self.root / "calls"
        ran = self.run_helper(helper, gh, bare)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual(notes(ran.stderr), [NOTE], ran.stderr)
        self.assertEqual(calls.read_bytes().split(b"\0")[:-1],
                         [b"pr", b"comment", b"17", b"--body", FAKE_TOKEN.encode()])


class PushOff(BoundedTestCase):
    """A push to the guarded repository, through the hook private-names.gitconfig registers."""

    env: dict[str, str]  # pyright: ignore[reportUninitializedInstanceVariable] # setUp owns these fixtures.
    remote: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    repo: Path  # pyright: ignore[reportUninitializedInstanceVariable]
    tip: str  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        (self.home / ".dotfiles").symlink_to(ROOT, target_is_directory=True)
        (self.home / ".gitconfig").symlink_to(ROOT / ".gitconfig")
        self.env = {
            "PATH": os.pathsep.join([str(ROOT / "shims"), str(real_binary("git").parent),
                                     str(real_binary("gitleaks").parent), os.defpath]),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.com",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.com",
        }
        rules = self.xdg / "gitleaks" / "private-names.toml"
        rules.parent.mkdir()
        _ = rules.write_text(RULES, encoding="utf-8")
        self.remote = self.root / "github.com" / "cybermonklabs" / "legion.git"
        self.repo = self.root / "work"
        _ = self.ok(
            "bash", "-ec",
            'git init -q --bare "$1"\n'
            + 'git clone -q "$1" "$2"\n'
            + 'git -C "$2" remote set-url origin https://github.com/cybermonklabs/legion.git\n'
            + 'git -C "$2" remote set-url --push origin "$1"',
            "init-push-fixture", str(self.remote), str(self.repo))
        self.tip = self.ok(
            "bash", "-ec",
            'printf "%s\\n" "$3" > "$1/secret"\n'
            + 'git -C "$1" add secret\n'
            + 'git -C "$1" -c commit.gpgSign=false commit -qm "Add the fixture secret"\n'
            + 'git -C "$1" rev-parse HEAD',
            "commit-push-fixture", str(self.repo), "", FAKE_TOKEN)

    def run_command(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        return self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
            list(args), cwd=self.repo if self.repo.exists() else self.root, env={**self.env, **env}, text=True)

    def ok(self, *args: str, **env: str) -> str:
        result = self.run_command(*args, **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def remote_tip(self) -> str:
        return self.ok("git", f"--git-dir={self.remote}", "rev-parse", "--verify", "--quiet", "refs/heads/main")

    def test_a_push_carrying_a_secret_goes_through_with_one_line(self) -> None:
        for setting in SETTINGS:
            with self.subTest(setting=setting or "the committed default"):
                _ = self.ok("git", f"--git-dir={self.remote}", "update-ref", "-d", "refs/heads/main")
                pushed = self.run_command("git", "push", "origin", "main", **setting)
                self.assertEqual(pushed.returncode, 0, pushed.stderr)
                self.assertEqual(notes(pushed.stderr), [NOTE], pushed.stderr)
                self.assertNotIn("private-names:", pushed.stderr)
                self.assertEqual(self.remote_tip(), self.tip)

    def test_the_same_push_is_refused_with_the_check_on(self) -> None:
        refused = self.run_command("git", "push", "origin", "main", DOTFILES_LEAK_CHECK="on")
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertNotIn(NOTE, refused.stderr)
        self.assertIn("private-names:", refused.stderr)
        absent = self.run_command("git", f"--git-dir={self.remote}", "show-ref", "--exists", "refs/heads/main")
        self.assertEqual(absent.returncode, 2, (absent.stdout, absent.stderr))


class OldGitPushOff(PushOff):
    """shims/git refuses a push that may go to Legion when the real git is older than 2.54.0,
    because such a git runs no configured hook and would skip the check. Off, there is no check to
    skip, so the push runs; it must still say so, rather than go quietly unchecked (sol-6-2 review
    of #920)."""

    @override
    def setUp(self) -> None:
        super().setUp()
        # A git that calls itself 2.53.0 and, like that release, runs no hook a configuration
        # file registers: a push gets a last empty hook.private-names.event, which drops the
        # registration. Every other call, the shim's own reads of that key included, reaches the
        # real git unchanged. It is first past shims/ on PATH, as the shim's release probe finds it.
        real = shlex.quote(str(real_binary("git")))
        old = write_executable(
            self.root / "old-git" / "git",
            '#!/bin/sh\n'
            + 'if [ "$1" = --version ]; then echo "git version 2.53.0"; exit 0; fi\n'
            + 'for argument in "$@"; do\n'
            + f'    [ "$argument" = push ] && exec {real} -c hook.private-names.event= "$@"\n'
            + 'done\n'
            + f'exec {real} "$@"\n')
        self.env["PATH"] = os.pathsep.join([str(ROOT / "shims"), str(old.parent),
                                            *self.env["PATH"].split(os.pathsep)[1:]])

    @override
    def test_a_push_carrying_a_secret_goes_through_with_one_line(self) -> None:
        for setting in SETTINGS:
            with self.subTest(setting=setting or "the committed default"):
                _ = self.ok("git", f"--git-dir={self.remote}", "update-ref", "-d", "refs/heads/main")
                pushed = self.run_command("git", "push", "origin", "main", **setting)
                self.assertEqual(pushed.returncode, 0, pushed.stderr)
                self.assertEqual(notes(pushed.stderr), [NOTE], pushed.stderr)
                self.assertNotIn("git shim: refusing this push", pushed.stderr)
                self.assertEqual(self.remote_tip(), self.tip)

    @override
    def test_the_same_push_is_refused_with_the_check_on(self) -> None:
        refused = self.run_command("git", "push", "origin", "main", DOTFILES_LEAK_CHECK="on")
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertNotIn(NOTE, refused.stderr)
        self.assertIn("git shim: refusing this push, which may go to Legion", refused.stderr)
        absent = self.run_command("git", f"--git-dir={self.remote}", "show-ref", "--exists", "refs/heads/main")
        self.assertEqual(absent.returncode, 2, (absent.stdout, absent.stderr))


class OldGitUnguardedPush(OldGitPushOff):
    """The older-git refusal matches every push URL holding "legion", wider than the destinations
    the hook guards. Its refusal keeps that scope; the off line must not, or a push the check never
    looked at would be reported as one it skipped (sol-6-2 review of #920)."""

    remote: Path  # setUp owns this fixture.

    @override
    def setUp(self) -> None:
        super().setUp()
        # A bare repository whose path names another host: "legion" is in it, so the shim's
        # prefilter matches, and the hook's own matcher does not.
        self.remote = self.root / "git.example.invalid" / "someone" / "legion.git"
        _ = self.ok("git", "init", "-q", "--bare", str(self.remote))
        _ = self.ok("git", "remote", "set-url", "--push", "origin", str(self.remote))

    @override
    def test_a_push_carrying_a_secret_goes_through_with_one_line(self) -> None:
        for setting in SETTINGS:
            with self.subTest(setting=setting or "the committed default"):
                _ = self.run_command("git", f"--git-dir={self.remote}", "update-ref", "-d", "refs/heads/main")
                pushed = self.run_command("git", "push", "origin", "main", **setting)
                self.assertEqual(pushed.returncode, 0, pushed.stderr)
                self.assertEqual(notes(pushed.stderr), [], pushed.stderr)
                self.assertEqual(self.remote_tip(), self.tip)


class OldGitHookStillRuns(OldGitPushOff):
    """shims/git passes on the line the hook gave it for a push the older-git path no longer
    refuses. A git that does run the configured hook after that, as the wrapper an image bakes
    does, must not say it again: the shim marks the environment for what it execs (sol-6-2
    container review of #920)."""

    @override
    def setUp(self) -> None:
        super().setUp()
        # The same simulated 2.53.0, except that it leaves the hook registration alone, so the
        # configured hook runs after the shim has spoken.
        _ = write_executable(
            self.root / "old-git" / "git",
            '#!/bin/sh\n'
            + 'if [ "$1" = --version ]; then echo "git version 2.53.0"; exit 0; fi\n'
            + f'exec {shlex.quote(str(real_binary("git")))} "$@"\n')

    def test_the_line_is_said_once_for_the_push(self) -> None:
        for setting in SETTINGS:
            with self.subTest(setting=setting or "the committed default"):
                _ = self.ok("git", f"--git-dir={self.remote}", "update-ref", "-d", "refs/heads/main")
                pushed = self.run_command("git", "push", "origin", "main", **setting)
                self.assertEqual(pushed.returncode, 0, pushed.stderr)
                self.assertEqual(notes(pushed.stderr), [NOTE], pushed.stderr)
                self.assertEqual(self.remote_tip(), self.tip)


class ImageWrapperOff(BoundedTestCase):
    """agentbox/pre-push-with-private-names, the wrapper an image puts at
    /opt/legion/githooks/pre-push: it feeds the same proposed updates to the private-names hook and
    then to the hook Legion's base image installed. Off, it must do no work of the private-names
    check, not even the temporary file that feeds it, and hand the inherited hook the caller's own
    standard input (sol-6-2 container review of #920)."""

    hooks: Path  # pyright: ignore[reportUninitializedInstanceVariable] # setUp owns these fixtures.
    inherited: Path  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        self.hooks = self.root / "githooks"
        self.inherited = self.root / "inherited-input"
        _ = write_executable(self.hooks / "pre-push",
                             (ROOT / "agentbox" / "pre-push-with-private-names").read_text(encoding="utf-8"))
        # The image installs the hook and the switch beside it (agentbox/Dockerfile).
        _ = write_executable(self.hooks / "private-names",
                             (ROOT / "scripts" / "private-names-pre-push").read_text(encoding="utf-8"))
        _ = (self.hooks / "leak-check.sh").write_text(
            (ROOT / "scripts" / "leak-check.sh").read_text(encoding="utf-8"), encoding="utf-8")
        _ = write_executable(self.hooks / "pre-push.base",
                             '#!/bin/sh\ncat > "$INHERITED_INPUT"\n')

    def run_hook(self, url: str = "https://github.com/cybermonklabs/legion.git", **env: str
                 ) -> subprocess.CompletedProcess[str]:
        updates = f"refs/heads/main {'0' * 40} refs/heads/main {'0' * 40}\n"
        return self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
            [str(self.hooks / "pre-push"), "origin", url],
            cwd=self.root, text=True, input=updates,
            env={"PATH": os.defpath, "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.xdg),
                 "INHERITED_INPUT": str(self.inherited), **env})

    def test_a_push_needs_no_temporary_directory_while_off(self) -> None:
        for setting in SETTINGS:
            with self.subTest(setting=setting or "the committed default"):
                self.inherited.unlink(missing_ok=True)
                ran = self.run_hook(TMPDIR=str(self.root / "no-such-directory"), **setting)
                self.assertEqual(ran.returncode, 0, ran.stderr)
                self.assertEqual(notes(ran.stderr), [NOTE], ran.stderr)
                self.assertEqual(self.inherited.read_text(encoding="utf-8").split()[0], "refs/heads/main")

    def test_an_inherited_hook_that_makes_its_own_file_still_runs(self) -> None:
        # Legion's inherited hook reads the updates into a temporary file of its own. Off, a
        # temporary directory that is gone must not turn the push into a refusal (sol-6-2 container
        # review of #920), so the wrapper leaves a TMPDIR that names no usable directory behind.
        _ = write_executable(self.hooks / "pre-push.base",
                             '#!/bin/sh\nset -eu\nupdates=$(mktemp)\ncat > "$updates"\n'
                             + 'cp "$updates" "$INHERITED_INPUT"\nrm -f -- "$updates"\n')
        # A directory a push cannot write, and one it can write but not enter: mode 0200 passes a
        # write test and still fails every mktemp in it (sol-6-2 container review of #920).
        unusable = self.root / "unusable-tmpdir"
        unusable.mkdir(mode=0o200)
        self.addCleanup(unusable.chmod, 0o700)
        for directory in (self.root / "no-such-directory", unusable):
            for setting in SETTINGS:
                with self.subTest(tmpdir=directory.name, setting=setting or "the committed default"):
                    self.inherited.unlink(missing_ok=True)
                    ran = self.run_hook(TMPDIR=str(directory), **setting)
                    self.assertEqual(ran.returncode, 0, ran.stderr)
                    self.assertEqual(notes(ran.stderr), [NOTE], ran.stderr)
                    self.assertEqual(self.inherited.read_text(encoding="utf-8").split()[0], "refs/heads/main")

    def test_a_push_the_hook_does_not_guard_is_not_silent(self) -> None:
        # A destination this repository's hook never guards must still say the check is off,
        # rather than pass with no word at all (sol-6-2 container review of #920).
        for setting in SETTINGS:
            with self.subTest(setting=setting or "the committed default"):
                self.inherited.unlink(missing_ok=True)
                ran = self.run_hook(url="https://github.com/theorem-labs/agent-infra.git",
                                    TMPDIR=str(self.tmpdir), **setting)
                self.assertEqual(ran.returncode, 0, ran.stderr)
                self.assertEqual(notes(ran.stderr), [NOTE], ran.stderr)
                self.assertEqual(self.inherited.read_text(encoding="utf-8").split()[0], "refs/heads/main")

    def test_the_same_push_is_refused_with_the_check_on(self) -> None:
        # No rules file, so the private-names hook refuses, and the inherited hook never runs.
        refused = self.run_hook(TMPDIR=str(self.tmpdir), DOTFILES_LEAK_CHECK="on")
        self.assertNotEqual(refused.returncode, 0, refused.stderr)
        self.assertNotIn(NOTE, refused.stderr)
        self.assertIn("private-names: no rules file", refused.stderr)
        self.assertFalse(self.inherited.exists(), "the inherited hook ran although the check refused the push")


class GhOff(BoundedTestCase):
    """shims/gh with its private-names helper, which every call to the guarded repository runs."""

    env: dict[str, str]  # pyright: ignore[reportUninitializedInstanceVariable] # setUp owns these fixtures.
    calls: Path  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        self.calls = self.root / "calls"
        fake_gh = write_executable(self.root / "bin" / "gh",
                                   '#!/bin/bash\nprintf "%s\\0" "$@" >> "$CALLS"\nexit 0\n')
        self.env = {
            "PATH": os.pathsep.join([str(fake_gh.parent), os.defpath]),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "CALLS": str(self.calls),
            "DOTFILES_DIR": str(ROOT),
            "GH_REPO": "cybermonklabs/legion",
            "GIT_CONFIG_NOSYSTEM": "1",
            "KNIVES_GH_BYPASS": "1",
        }
        # No private-names rules file: with the check on, the helper refuses every write for it.

    def gh(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        self.calls.unlink(missing_ok=True)
        return self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
            [str(ROOT / "shims" / "gh"), *args], cwd=self.root, env={**self.env, **env}, text=True)

    def test_an_agents_write_goes_through_with_one_line(self) -> None:
        for setting in SETTINGS:
            with self.subTest(setting=setting or "the committed default"):
                sent = self.gh("pr", "comment", "17", "--body", FAKE_TOKEN, OMP_SESSION_ID=SESSION, **setting)
                self.assertEqual(sent.returncode, 0, sent.stderr)
                self.assertEqual(notes(sent.stderr), [NOTE], sent.stderr)
                self.assertEqual(self.calls.read_bytes().split(b"\0")[:-1],
                                 [b"pr", b"comment", b"17", b"--body", FAKE_TOKEN.encode()])

    def test_a_persons_write_goes_through_with_one_line(self) -> None:
        # No session marker: the private-names helper alone would have refused this write, for
        # the rules file this fixture has none of.
        for setting in SETTINGS:
            with self.subTest(setting=setting or "the committed default"):
                sent = self.gh("pr", "comment", "17", "--body", FAKE_TOKEN, **setting)
                self.assertEqual(sent.returncode, 0, sent.stderr)
                self.assertEqual(notes(sent.stderr), [NOTE], sent.stderr)

    def test_a_descriptor_body_needs_no_temporary_directory_while_off(self) -> None:
        # Off, nothing reads the body before gh does: a session whose TMPDIR is gone still gets its
        # write through (sol-6-2 review of #920).
        line = 'exec "$GH" pr comment 17 --body-file <(printf "%s\\n" "$BODY")'
        for setting in SETTINGS:
            with self.subTest(setting=setting or "the committed default"):
                self.calls.unlink(missing_ok=True)
                sent: subprocess.CompletedProcess[str] = self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
                    ["bash", "-c", line], cwd=self.root, text=True,
                    env={**self.env, "GH": str(ROOT / "shims" / "gh"), "BODY": FAKE_TOKEN,
                         "TMPDIR": str(self.root / "no-such-directory"), "OMP_SESSION_ID": SESSION, **setting})
                self.assertEqual(sent.returncode, 0, sent.stderr)
                self.assertEqual(notes(sent.stderr), [NOTE], sent.stderr)
                self.assertEqual(self.calls.read_bytes().split(b"\0")[:3], [b"pr", b"comment", b"17"])

    def test_a_tree_without_the_switch_leaves_the_call_as_it_was(self) -> None:
        # A caller may point DOTFILES_DIR at a tree that holds no switch file, as an installed
        # checkout older than this change is. The shim reads the switch of the checkout it is in,
        # and a copy outside any checkout reads the environment alone; neither may end the call
        # (sol-6-2 review of #920).
        stale = self.root / "stale-tree"
        stale.mkdir()
        # The agent configuration directory already exists, so the shim needs nothing else of that
        # tree: without it the shim runs scripts/gh-agent-config from there, which is a separate
        # dependency on DOTFILES_DIR and not this one.
        agent_config = self.xdg / "gh-agent"
        agent_config.mkdir()
        _ = (agent_config / "hosts.yml").write_text("github.com:\n    oauth_token: placeholder\n", encoding="utf-8")
        _ = (agent_config / "config.yml").write_text("", encoding="utf-8")
        for setting in ({"DOTFILES_LEAK_CHECK": "off"}, {"DOTFILES_LEAK_CHECK": "on"}):
            with self.subTest(setting=setting):
                sent = self.gh("version", DOTFILES_DIR=str(stale), OMP_SESSION_ID=SESSION, **setting)
                self.assertEqual(sent.returncode, 0, sent.stderr)
                self.assertEqual(self.calls.read_bytes().split(b"\0")[:-1], [b"version"])

    def test_which_gh_command_groups_reach_a_check_at_all(self) -> None:
        # A declared limit, not a claim of coverage. shims/gh hands only `api`, `pr`, `issue` and
        # a call starting with a flag to the private-names helper, so a person's write in any
        # other group — `gh release edit --notes …`, which a reviewer of #920 found at 1f8e635b —
        # reaches gh with nothing read and nothing said, in every state of the switch. Measured at
        # origin/main 5ef8c9cbd and at #920's branch: byte for byte the same
        # (/mnt/scratch/sami/session-tmp/01a27c74/release-control.sh). Closing it would scan where
        # nothing scanned before, which is installing a check, and Sami asked for no check until
        # one runs in under a second (dispatch://INFRA-3905, 2026-12-25 15:02Z). This case pins
        # the set, so a change to it is a decision somebody took rather than a surprise.
        for group, reaches_a_check in (("pr", True), ("issue", True),
                                       ("release", False), ("gist", False)):
            with self.subTest(group=group):
                sent = self.gh(group, "edit", "9", "--body", FAKE_TOKEN, DOTFILES_LEAK_CHECK="on")
                reached = "private-names:" in sent.stderr
                self.assertEqual(reached, reaches_a_check, sent.stderr)
                self.assertEqual(self.calls.exists(), not reaches_a_check,
                                 "the call reached gh exactly where no check reads it")

    def test_the_private_names_helper_refuses_writes_with_the_check_on(self) -> None:
        for who, marker in (("agent", {"OMP_SESSION_ID": SESSION}), ("person", {})):
            with self.subTest(caller=who):
                refused = self.gh("pr", "comment", "17", "--body", FAKE_TOKEN, DOTFILES_LEAK_CHECK="on", **marker)
                self.assertNotEqual(refused.returncode, 0, refused.stderr)
                self.assertNotIn(NOTE, refused.stderr)
                self.assertIn("private-names: no rules file", refused.stderr)
                self.assertFalse(self.calls.exists(), "gh ran although the private-names helper refused the call")


class TheSurfaceIsDerived(BoundedTestCase):
    """Six review rounds each found a program the round before had not listed. The list is not the
    fix; the way it is made is. SURFACE above is re-derived here by the four searches declared
    beside it, so a file that enters the surface fails this case until somebody gives it a rule
    and says whether it has a test, and a seventh round re-runs the search instead of re-reasoning
    the list. The words guard below is the same instinct applied to the text of the lines."""

    def found_by(self, pattern: str) -> set[str]:
        """The committed, non-test files PATTERN matches, as `git grep -l -E` finds them, with
        files not yet committed included so a program added this minute is in the surface too."""
        done = subprocess.run(
            ["git", "-C", str(ROOT), "grep", "-l", "--untracked", "-E", pattern,
             "--", ".", ":!*/tests/*", ":!tests/*"],
            capture_output=True, text=True, check=False, timeout=120)
        self.assertIn(done.returncode, (0, 1), done.stderr)
        return {name for name in done.stdout.split("\n") if name}

    def test_the_declared_surface_is_what_the_searches_find(self) -> None:
        found: set[str] = set()
        for name, pattern in (("prints", PRINTS), ("names", NAMES), ("execs", EXECS),
                              ("registers", REGISTERS), ("carries", CARRIES)):
            hits = self.found_by(pattern)
            # A search that matched nothing has not agreed with anything; it has read nothing.
            self.assertNotEqual(hits, set(), f"the {name} search matched no file at all")
            found |= hits
        undeclared = sorted(found - set(SURFACE))
        self.assertEqual(undeclared, [],
                         "these files are in the leak-check surface and no rule names them; "
                         + "add each to SURFACE with the rule it follows and its test, or 'no test'")
        gone = sorted(set(SURFACE) - found)
        self.assertEqual(gone, [], "SURFACE declares these files and no search finds them any more")

    def test_only_the_one_place_can_say_a_line(self) -> None:
        self.assertEqual(sorted(self.found_by(PRINTS)), ["scripts/leak-check.sh"])


class OnePlaceHoldsTheWords(BoundedTestCase):
    """Each of four review rounds found another program that kept a copy of a line, or of a marker
    name, and then disagreed with the rest about when to say it. Every copy outside
    scripts/leak-check.sh is that bug waiting to happen again, so this counts them in the committed
    tree: the one file that decides holds each line and each marker, and no other program does."""

    def test_no_program_keeps_a_copy_of_a_line_or_of_a_marker(self) -> None:
        listed = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"],
                                capture_output=True, text=True, check=True, timeout=60)
        tracked = [name for name in listed.stdout.split("\0") if name and "tests/" not in name]
        # An empty walk would pass every case below in silence, so say what was read.
        self.assertGreater(len(tracked), 100, "git listed no committed tree to read")
        self.assertIn("scripts/leak-check.sh", tracked)
        for needle in (NOTE, "DOTFILES_LEAK_CHECK_NOTED"):
            with self.subTest(holds=needle):
                holders: list[str] = []
                for name in tracked:
                    try:
                        text = (ROOT / name).read_text(encoding="utf-8")
                    except (OSError, UnicodeDecodeError):
                        continue
                    if needle in text:
                        holders.append(name)
                self.assertEqual(holders, ["scripts/leak-check.sh"])


class NoSwitchFileKeepsTheCheck(PushOff):
    """A program that finds no scripts/leak-check.sh keeps the check and says nothing, which is the
    safe side: it can neither claim a check is off nor skip one. The copies of the notice that
    stood in for the file, in shims/gh and scripts/private-names-pre-push, are gone with it, and
    nothing reads DOTFILES_LEAK_CHECK without the file that gives that value its meaning. This
    fixture pushes through a mirror of the checkout that holds every file but the switch."""

    tree: Path  # pyright: ignore[reportUninitializedInstanceVariable] # setUp owns this fixture.

    @override
    def setUp(self) -> None:
        super().setUp()
        self.tree = mirror_without_the_switch(self.root / "no-switch")
        self.assertTrue((self.tree / "scripts" / "private-names-pre-push").exists(),
                        "the mirror holds no hook to run")
        self.assertFalse((self.tree / "scripts" / "leak-check.sh").exists(),
                         "the mirror holds the switch these cases are about")
        # Both the shim on PATH and the hook ~/.gitconfig registers come from the mirror.
        (self.home / ".dotfiles").unlink()
        (self.home / ".dotfiles").symlink_to(self.tree, target_is_directory=True)
        self.env["PATH"] = os.pathsep.join([str(self.tree / "shims"),
                                            *self.env["PATH"].split(os.pathsep)[1:]])

    @override
    def test_a_push_carrying_a_secret_goes_through_with_one_line(self) -> None:
        # The push the parent class lets through with one line. Here the hook reads no switch, so
        # it scans, finds the planted secret and refuses, and says nothing of a switch it never
        # read.
        for setting in SETTINGS:
            with self.subTest(setting=setting or "the committed default"):
                refused = self.run_command("git", "push", "origin", "main", **setting)
                self.assertEqual(refused.returncode, 1, refused.stderr)
                self.assertEqual(notes(refused.stderr), [], refused.stderr)
                self.assertIn("private-names:", refused.stderr)
                absent = self.run_command("git", f"--git-dir={self.remote}", "show-ref", "--exists",
                                          "refs/heads/main")
                self.assertEqual(absent.returncode, 2, (absent.stdout, absent.stderr))


class NoSwitchFileKeepsTheOldGitRefusal(NoSwitchFileKeepsTheCheck):
    """shims/git's own reading of the switch, through the same mirror: an older git runs no
    configured hook, so off lets such a push by with a line. With no switch file the shim keeps
    its refusal instead."""

    @override
    def setUp(self) -> None:
        super().setUp()
        old = write_executable(
            self.root / "old-git" / "git",
            '#!/bin/sh\n'
            + 'if [ "$1" = --version ]; then echo "git version 2.53.0"; exit 0; fi\n'
            + f'exec {shlex.quote(str(real_binary("git")))} "$@"\n')
        self.env["PATH"] = os.pathsep.join([str(self.tree / "shims"), str(old.parent),
                                            *self.env["PATH"].split(os.pathsep)[1:]])

    @override
    def test_a_push_carrying_a_secret_goes_through_with_one_line(self) -> None:
        for setting in SETTINGS:
            with self.subTest(setting=setting or "the committed default"):
                refused = self.run_command("git", "push", "origin", "main", **setting)
                self.assertEqual(refused.returncode, 1, refused.stderr)
                self.assertEqual(notes(refused.stderr), [], refused.stderr)
                self.assertIn("git shim: refusing this push, which may go to Legion", refused.stderr)

    @override
    def test_the_same_push_is_refused_with_the_check_on(self) -> None:
        refused = self.run_command("git", "push", "origin", "main", DOTFILES_LEAK_CHECK="on")
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertNotIn(NOTE, refused.stderr)
        self.assertIn("git shim: refusing this push, which may go to Legion", refused.stderr)


class TheOnePlaceThatDecides(BoundedTestCase):
    """scripts/leak-check.sh answers "is the check off, and what is the person told" for every
    program in this repository that can print a notice, and is the only one of them that prints a
    line. These cases run the function itself."""

    @override
    def setUp(self) -> None:
        super().setUp()
        self.private_home()

    def switch(self, committed: str) -> Path:
        """A copy of scripts/leak-check.sh whose committed value is COMMITTED."""
        text = (ROOT / "scripts" / "leak-check.sh").read_text(encoding="utf-8")
        old = f"DOTFILES_LEAK_CHECK_DEFAULT={committed_default()}"
        self.assertIn(old, text)
        path = self.root / f"switch-{committed}.sh"
        _ = path.write_text(text.replace(old, f"DOTFILES_LEAK_CHECK_DEFAULT={committed}"), encoding="utf-8")
        return path

    def say(self, committed: str, **env: str) -> subprocess.CompletedProcess[str]:
        return self.launch(  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType] # text=True returns strings.
            ["sh", "-c", SAY, "_", str(self.switch(committed))], cwd=self.root, text=True,
            env={"PATH": os.defpath, "HOME": str(self.home), "XDG_CONFIG_HOME": str(self.xdg), **env})

    def assert_said(self, result: subprocess.CompletedProcess[str], lines: list[str], marker: str) -> None:
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr.splitlines(), lines, result.stderr)
        self.assertEqual(result.stdout, marker, result.stdout)

    def test_off_says_the_line_and_on_says_nothing(self) -> None:
        self.assert_said(self.say("off"), [NOTE], "1")
        self.assert_said(self.say("on"), [], "no")

    def test_one_line_for_the_command_a_person_ran(self) -> None:
        # A marker the environment already carries is the line a program earlier in this command
        # said, so it is not said again.
        self.assert_said(self.say("off", DOTFILES_LEAK_CHECK_NOTED="1"), [], "1")


if __name__ == "__main__":
    import unittest

    _ = unittest.main()
