#!/usr/bin/env python3
"""shims/git refuses an agent session's `git stash` in a clone with linked worktrees, whose one stash list every
worktree of the clone shares; `stash list`, `stash show`, the help, `stash create` (a commit object, no entry), a clone
with no linked worktree, a call outside any repository and a person's call run as git runs them. Against the real git,
in scratch repositories, each command started with BoundedTestCase.launch. Each repository holds one stash entry,
another session's, and uncommitted work of its own in files the entry does not touch, so an unrefused pop or drop
would take the entry and change the list."""
from __future__ import annotations

import os
import subprocess
import unittest
from pathlib import Path
from typing import override

from bounded_launch import ROOT, BoundedTestCase, base_environment

REAL_GIT = "/usr/bin/git"
SESSION = "01a0fa64-b3a5-7415-b143-c2a338b5da8b"
REFUSAL = "git shim: `git stash` is refused in an agent session in a clone with linked worktrees."
ADVICE = "Commit your changes to your own branch instead."
WORK = "my uncommitted work\n"
UNTRACKED = "my untracked work\n"


class GitStashShim(BoundedTestCase):
    person: dict[str, str]  # pyright: ignore[reportUninitializedInstanceVariable]
    agent: dict[str, str]  # pyright: ignore[reportUninitializedInstanceVariable]
    repo: Path  # pyright: ignore[reportUninitializedInstanceVariable]

    @override
    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        config = self.root / "gitconfig"
        _ = config.write_text(
            "[user]\n\tname = Stash Test\n\temail = stash-test@example.invalid\n" + "[init]\n\tdefaultBranch = main\n",
            encoding="utf-8",
        )
        # No GIT_* of the caller's: GIT_DIR or GIT_WORK_TREE from a hook would point every call below at its repository.
        inherited = {name: value for name, value in base_environment().items() if not name.startswith("GIT_")}
        self.person = {
            **inherited,
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "PATH": f"{ROOT / 'shims'}{os.pathsep}{os.environ['PATH']}",
            "GIT_CONFIG_GLOBAL": str(config),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CEILING_DIRECTORIES": str(self.root),
        }
        self.agent = {**self.person, "OMP_SESSION_ID": SESSION}
        self.repo = self.tmpdir / "repo"
        self.repo.mkdir()
        _ = self.real("init", "-q")
        for name in ("theirs.txt", "mine.txt"):
            _ = (self.repo / name).write_text("committed\n", encoding="utf-8")
        _ = self.real("add", "theirs.txt", "mine.txt")
        _ = self.real("commit", "-q", "-m", "init")
        _ = (self.repo / "theirs.txt").write_text("stashed by another session\n", encoding="utf-8")
        _ = self.real("stash", "push", "-q", "-m", "another session's entry")
        self.add_work(self.repo)

    def add_work(self, tree: Path) -> None:
        """Uncommitted work in TREE: an edit of a tracked file the stash entry does not touch, and an untracked file."""
        _ = (tree / "mine.txt").write_text(WORK, encoding="utf-8")
        _ = (tree / "new.txt").write_text(UNTRACKED, encoding="utf-8")

    def run_git(self, git: str, *args: str, cwd: Path | None, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        result: subprocess.CompletedProcess[str] = self.launch([git, *args], cwd=cwd or self.repo, env=env)
        return result

    def real(self, *args: str, cwd: Path | None = None) -> str:
        """The real git's stdout for ARGS, past shims/git, as a person; the call must succeed."""
        result = self.run_git(REAL_GIT, *args, cwd=cwd, env=self.person)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def git(self, *args: str, cwd: Path | None = None, agent: bool = True) -> subprocess.CompletedProcess[str]:
        """`git ARGS` through shims/git, as the agent session or the person."""
        return self.run_git("git", *args, cwd=cwd, env=self.agent if agent else self.person)

    def stash_list(self) -> list[str]:
        """Each stash entry with its commit, so an entry replaced under the same name shows."""
        return self.real("stash", "list", "--format=%H %gd %gs").splitlines()

    def state(self, tree: Path) -> tuple[list[str], str, str, str, dict[str, str]]:
        """What a refused call leaves as it was: the stash, every ref, and TREE's HEAD, index and files."""
        return (
            self.stash_list(),
            self.real("for-each-ref", "--format=%(objectname) %(refname)"),
            self.real("rev-parse", "HEAD", cwd=tree),
            self.real("status", "--porcelain=v1", "--untracked-files=all", cwd=tree),
            {path.name: path.read_text(encoding="utf-8") for path in sorted(tree.glob("*.txt"))},
        )

    def common(self) -> str:
        return self.real("rev-parse", "--path-format=absolute", "--git-common-dir").strip()

    def link_worktree(self) -> Path:
        """A linked worktree of self.repo, holding uncommitted work of its own."""
        linked = self.tmpdir / "linked"
        _ = self.real("worktree", "add", "-q", "--detach", str(linked))
        self.add_work(linked)
        return linked

    def assert_refused(self, result: subprocess.CompletedProcess[str], common: str) -> None:
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(REFUSAL, result.stderr)
        self.assertIn(f"The stash lives in {common} ", result.stderr)
        self.assertIn(ADVICE, result.stderr)

    def test_an_agents_stash_is_refused_in_a_clone_with_a_linked_worktree(self) -> None:
        linked = self.link_worktree()
        common = self.common()
        saved = self.real("stash", "create").strip()
        self.assertEqual(len(self.stash_list()), 1)
        calls = (
            ("stash",),
            ("stash", "-u"),
            ("stash", "push", "-m", "mine"),
            ("stash", "save", "mine"),
            ("stash", "pop"),
            ("stash", "apply"),
            ("stash", "drop"),
            ("stash", "clear"),
            ("stash", "store", "-m", "mine", saved),
            ("stash", "branch", "from-theirs"),
        )
        for tree in (self.repo, linked):
            for call in calls:
                with self.subTest(tree=tree.name, call=call):
                    before = self.state(tree)
                    self.assert_refused(self.git(*call, cwd=tree), common)
                    self.assertEqual(self.state(tree), before)
        outside = self.root / "outside"
        outside.mkdir()
        selected = (
            ("-C", str(linked), "stash", "drop"),
            (f"--git-dir={common}/worktrees/linked", f"--work-tree={linked}", "stash", "drop"),
            ("-c", "alias.unstash=stash drop", "-C", str(linked), "unstash"),
        )
        for call in selected:
            with self.subTest(cwd="outside", call=call):
                before = self.state(linked)
                self.assert_refused(self.git(*call, cwd=outside), common)
                self.assertEqual(self.state(linked), before)

    def test_an_agents_stash_is_refused_when_the_registrations_are_behind_a_link_or_unreadable(self) -> None:
        linked = self.link_worktree()
        common = self.common()
        worktrees = Path(common) / "worktrees"
        # Two levels under the common directory, so the registration's `commondir` (`../..`) still names it.
        registration = Path(common) / "moved" / "linked"
        registration.parent.mkdir()
        _ = (worktrees / "linked").rename(registration)
        (worktrees / "linked").symlink_to(registration)
        moved = self.root / "registrations"
        with self.subTest(case="a registration that is a symlink, from its linked worktree"):
            self.assertIn(str(linked), self.real("worktree", "list"))
            before = self.state(linked)
            self.assert_refused(self.git("stash", "drop", cwd=linked), common)
            self.assertEqual(self.state(linked), before)
        _ = worktrees.rename(moved)
        worktrees.symlink_to(moved)
        with self.subTest(case="a symlink to the registrations"):
            self.assertIn(str(linked), self.real("worktree", "list"))
            before = self.state(self.repo)
            self.assert_refused(self.git("stash", "drop"), common)
            self.assertEqual(self.state(self.repo), before)
        with self.subTest(case="registrations this user cannot list"):
            if os.geteuid() == 0:
                self.skipTest("root reads a directory whatever its mode")
            moved.chmod(0o300)
            self.addCleanup(moved.chmod, 0o755)
            before = self.state(self.repo)
            self.assert_refused(self.git("stash", "drop"), common)
            self.assertEqual(self.state(self.repo), before)

    def test_an_agents_stash_list_show_help_and_create_run_in_a_clone_with_a_linked_worktree(self) -> None:
        _ = self.link_worktree()
        for call in (("stash", "list"), ("stash", "show"), ("stash", "show", "-p", "stash@{0}"), ("stash", "-h")):
            with self.subTest(call=call):
                before = self.state(self.repo)
                expected = self.run_git(REAL_GIT, *call, cwd=None, env=self.agent)
                self.assertNotEqual(expected.stdout, "")
                result = self.git(*call)
                self.assertEqual((result.returncode, result.stdout, result.stderr),
                                 (expected.returncode, expected.stdout, expected.stderr))
                self.assertEqual(self.state(self.repo), before)
        with self.subTest(call=("stash", "create")):
            before = self.state(self.repo)
            result = self.git("stash", "create")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.real("show", f"{result.stdout.strip()}:mine.txt"), WORK)
            self.assertEqual(self.state(self.repo), before)

    def test_an_agents_stash_outside_any_repository_gets_gits_own_answer(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        expected = self.run_git(REAL_GIT, "stash", "push", cwd=outside, env=self.agent)
        self.assertEqual(expected.returncode, 128, expected.stderr)
        result = self.git("stash", "push", cwd=outside)
        self.assertEqual((result.returncode, result.stdout, result.stderr),
                         (expected.returncode, expected.stdout, expected.stderr))

    def test_an_agents_stash_runs_in_a_clone_with_no_linked_worktree(self) -> None:
        worktrees = self.repo / ".git" / "worktrees"

        def removed_worktree() -> None:
            removed = self.link_worktree()
            _ = self.real("worktree", "remove", "--force", str(removed))

        def junk_file() -> None:
            worktrees.mkdir(exist_ok=True)
            _ = (worktrees / ".DS_Store").write_text("", encoding="utf-8")

        cases = (
            ("never had one", lambda: None),
            ("its one linked worktree removed", removed_worktree),
            ("an empty worktrees directory", lambda: worktrees.mkdir(exist_ok=True)),
            ("a worktrees directory holding only a file", junk_file),
        )
        for case, prepare in cases:
            with self.subTest(case=case):
                prepare()
                self.assertEqual(len(self.real("worktree", "list").splitlines()), 1)
                self.assert_stash_round_trip(agent=True)

    def test_a_persons_stash_runs_in_a_clone_with_a_linked_worktree(self) -> None:
        _ = self.link_worktree()
        self.assert_stash_round_trip(agent=False)

    def assert_stash_round_trip(self, agent: bool) -> None:
        """`git stash push` through the shim saves self.repo's work as a new entry, and `git stash pop` restores it."""
        before = self.stash_list()
        pushed = self.git("stash", "push", "-m", "mine", agent=agent)
        self.assertEqual(pushed.returncode, 0, pushed.stderr)
        after = self.stash_list()
        self.assertEqual(len(after), len(before) + 1, after)
        self.assertIn("On main: mine", after[0])
        self.assertEqual((self.repo / "mine.txt").read_text(encoding="utf-8"), "committed\n")
        popped = self.git("stash", "pop", agent=agent)
        self.assertEqual(popped.returncode, 0, popped.stderr)
        self.assertEqual(self.stash_list(), before)
        self.assertEqual((self.repo / "mine.txt").read_text(encoding="utf-8"), WORK)


if __name__ == "__main__":
    _ = unittest.main()
