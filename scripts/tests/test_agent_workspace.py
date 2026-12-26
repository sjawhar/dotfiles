#!/usr/bin/env python3
"""Regression tests for agent-workspace: a second tree of one repository shares its objects.

The case these were written for: on 2026-10-30, eight children of
~/.worktrees/<task repo> each held an object store of its own, 19.0 GB for one
repository whose history is 4.8 GB, and the root filesystem of sami-rocqperf reached 14 MiB
free. The tests build the same shape in miniature and check the six things the provisioner
must get right: the default shares, the flag that does not is the flag, removal clears the
registration the source keeps, removal takes off the lock shims/git puts on an agent session's
tree and no other lock, a tree whose source is gone is named rather than handed over broken,
and a colocated jj workspace leaves neither its jj workspace nor its git registration behind. Beside
those: an explicit --branch or --base is honored on every path or refused, never ignored, and a
removal cut short leaves nothing registered at the workspace's path and is finished by the next rm.
"""

import importlib.machinery
import importlib.util
import io
import os
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "agent-workspace"
LOADER = importlib.machinery.SourceFileLoader("agent_workspace", str(SCRIPT))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
assert SPEC is not None
AW = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(AW)
SHIMS = Path(__file__).resolve().parents[2] / "shims"
# shims/git tells an agent session by these (agent_context), by a gh-app-routes include in
# GIT_CONFIG_*, and by a command over SSH with no terminal. The test's "outside" carries none of
# them: with the four session markers alone it kept the runner's own CLAUDECODE and SSH_CONNECTION,
# so under an omp session that has them the shim locked the "outside" add and 8 subtests failed.
AGENT_MARKERS = ("OMP_SESSION_ID", "PI_SESSION_FILE", "PI_TOOL_BRIDGE_URL", "AGENTBOX_SESSION",
                 "CLAUDECODE", "ENVOY_SESSION_ID", "AGENT_SHIM_AGENT", "LEGION_ROLE", "LEGION_TREE",
                 "LEGION_CONTROLLER", "LEGION_DAEMON_URL", "SSH_CONNECTION", "SSH_TTY")
# What shims/git writes on every `git worktree add` an agent session runs.
ADD_LOCK = "agent session: locked on add (AGENTC-431)"
# What shims/jj writes on the git worktree of a `jj workspace add` shims/git did not lock.
JJ_LOCK = "jj shim: locked on add (AGENTC-431)"

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}
HAVE_JJ = shutil.which("jj") is not None
USER = pwd.getpwuid(os.getuid()).pw_name


def git(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True, text=True
    )


class WorkspaceCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.src = self.base / "src"
        self.wt = self.base / "worktrees"
        self.src.mkdir()
        self.wt.mkdir()
        self.origin = self.base / "origin.git"
        git("init", "-q", "--bare", str(self.origin), cwd=self.base)
        self.source = self.src / "proj"
        git("clone", "-q", str(self.origin), str(self.source), cwd=self.base)
        (self.source / "file.txt").write_text("one\n")
        git("add", "-A", cwd=self.source)
        git("commit", "-qm", "init", cwd=self.source)
        git("branch", "-M", "main", cwd=self.source)
        git("push", "-q", "-u", "origin", "main", cwd=self.source)
        os.environ["AGENT_WORKSPACE_SRC"] = str(self.src)
        os.environ["AGENT_WORKSPACE_ROOT"] = str(self.wt)
        self.addCleanup(os.environ.pop, "AGENT_WORKSPACE_SRC", None)
        self.addCleanup(os.environ.pop, "AGENT_WORKSPACE_ROOT", None)
        # The suite itself often runs INSIDE an agent box, whose AGENTBOX_* variables would
        # otherwise decide where these trees go. Each case says for itself whether it is in a box.
        box_env = {k: os.environ.get(k) for k in ("AGENTBOX_BOX", "AGENTBOX_DIRS", "AGENTBOX_IDENTITY_FILE")}
        os.environ.pop("AGENTBOX_BOX", None)
        os.environ.pop("AGENTBOX_DIRS", None)
        os.environ["AGENTBOX_IDENTITY_FILE"] = str(self.base / "no-identity-file")

        def restore_box() -> None:
            for key, value in box_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

        self.addCleanup(restore_box)

    def run_aw(self, *argv: str) -> tuple[int, str]:
        buf = io.StringIO()
        try:
            with redirect_stdout(buf):
                code = AW.main(list(argv))
        except SystemExit as exc:
            code = int(exc.code or 0)
        return code, buf.getvalue()

    def object_dirs(self, tree: Path) -> bool:
        """Does this tree carry an object store of its own?"""
        return (tree / ".git").is_dir() and not (tree / ".git" / "objects" / "info" / "alternates").is_file()

    def object_disk_bytes(self, gitdir: Path) -> int:
        objects = gitdir / "objects"
        inodes = {}
        for path in [objects, *objects.rglob("*")]:
            st = path.lstat()
            inodes[(st.st_dev, st.st_ino)] = st.st_blocks * 512
        return sum(inodes.values())


class AgentWorkspaceTest(WorkspaceCase):
    # ------------------------------------------------------------------ the default

    def test_new_without_a_flag_makes_a_worktree_that_carries_no_objects(self) -> None:
        code, _ = self.run_aw("new", "proj", "alpha")
        self.assertEqual(code, 0)
        tree = self.wt / "proj" / "alpha"
        self.assertTrue((tree / "file.txt").is_file(), "the working tree was not written")
        self.assertTrue((tree / ".git").is_file(), "a worktree's .git must be a pointer file")
        self.assertFalse(self.object_dirs(tree))

    def assert_new_does_not_copy_objects(self, name: str) -> None:
        before = git("count-objects", "-v", cwd=self.source).stdout
        code, output = self.run_aw("new", "proj", name)
        self.assertEqual(code, 0, output)
        after = git("count-objects", "-v", cwd=self.source).stdout
        self.assertEqual(before, after, "new copied objects into the source")
        self.assertFalse(self.object_dirs(self.wt / "proj" / name))

    def test_a_second_workspace_adds_no_second_object_store(self) -> None:
        self.assertEqual(self.run_aw("new", "proj", "alpha")[0], 0)
        self.assert_new_does_not_copy_objects("beta")

    def test_object_copy_control_fails_no_copy_assertion(self) -> None:
        real_run = AW.run

        def copy_object(args, cwd=None, check=True, input=None):
            result = real_run(args, cwd=cwd, check=check, input=input)
            if args[:3] == ["git", "worktree", "add"]:
                subprocess.run(
                    ["git", "hash-object", "-w", "--stdin"], cwd=self.source,
                    env=GIT_ENV, input="a copied object\n", text=True,
                    check=True, capture_output=True,
                )
            return result

        with mock.patch.object(AW, "run", side_effect=copy_object):
            with self.assertRaisesRegex(AssertionError, "new copied objects into the source"):
                self.assert_new_does_not_copy_objects("copied")

    def test_new_reports_source_objects_without_worktree_metadata(self) -> None:
        expected = self.object_disk_bytes(self.source / ".git")
        self.assertGreater(expected, 0)
        code, output = self.run_aw("new", "proj", "plain")
        self.assertEqual(code, 0, output)
        self.assertIn(f"({AW.human(expected)} of objects)", output)

    def test_list_reports_clone_own_objects_without_walking_metadata(self) -> None:
        code, output = self.run_aw("new", "proj", "solo", "--independent")
        self.assertEqual(code, 0, output)
        tree = self.wt / "proj" / "solo"
        expected = self.object_disk_bytes(tree / ".git")
        self.assertGreater(expected, 0)
        with mock.patch.object(AW, "tree_size", side_effect=AssertionError("walked metadata")):
            code, output = self.run_aw("list", "proj")
        self.assertEqual(code, 1, output)
        self.assertIn(f"own object store {AW.human(expected)}", output)

    @unittest.skipUnless(HAVE_JJ, "jj not installed")
    def test_list_reports_non_colocated_jj_git_objects(self) -> None:
        tree = self.wt / "proj" / "jj-private"
        tree.parent.mkdir(parents=True)
        subprocess.run(["jj", "git", "init", "--no-colocate", str(tree)],
                       check=True, capture_output=True, env=GIT_ENV)
        store = tree / ".jj" / "repo" / "store" / "git"
        subprocess.run(["git", f"--git-dir={store}", "hash-object", "-w", "--stdin"],
                       input="private object\n", text=True, check=True, capture_output=True, env=GIT_ENV)
        expected = self.object_disk_bytes(store)
        self.assertGreater(expected, 0)
        code, output = self.run_aw("list", "proj")
        self.assertEqual(code, 1, output)
        self.assertIn(f"own object store {AW.human(expected)}", output)

    def test_rm_does_not_measure_clone_object_store(self) -> None:
        code, output = self.run_aw("new", "proj", "solo", "--independent")
        self.assertEqual(code, 0, output)
        with mock.patch.object(AW, "object_bytes", side_effect=AssertionError("measured objects")):
            code, output = self.run_aw("rm", str(self.wt / "proj" / "solo"))
        self.assertEqual(code, 0, output)

    def test_the_independent_flag_is_what_costs_a_second_object_store(self) -> None:
        code, _ = self.run_aw("new", "proj", "solo", "--independent")
        self.assertEqual(code, 0)
        self.assertTrue(self.object_dirs(self.wt / "proj" / "solo"))

    def test_separate_repo_borrows_objects_and_records_the_borrower(self) -> None:
        code, _ = self.run_aw("new", "proj", "sep", "--separate-repo")
        self.assertEqual(code, 0)
        tree = self.wt / "proj" / "sep"
        alt = tree / ".git" / "objects" / "info" / "alternates"
        self.assertTrue(alt.is_file(), "a --shared clone must borrow through alternates")
        self.assertIn(str(self.source / ".git" / "objects"), alt.read_text())
        self.assertIn(str(tree), AW.read_borrowers(self.source))
        # Automatic maintenance in the source must be off, or its gc can prune what the
        # borrower alone needs.
        self.assertEqual(
            git("config", "--get", "gc.auto", cwd=self.source).stdout.strip(), "0"
        )

    def test_separate_repo_starts_the_requested_branch_at_the_explicit_base(self) -> None:
        base = git("rev-parse", "HEAD", cwd=self.source).stdout.strip()
        (self.source / "file.txt").write_text("two\n")
        git("commit", "-qam", "advance source default", cwd=self.source)
        git("branch", "-m", "fix", cwd=self.source)

        code, output = self.run_aw(
            "new", "proj", "sep", "--separate-repo", "--branch", "fix/topic", "--base", base
        )
        self.assertEqual(code, 0, output)
        tree = self.wt / "proj" / "sep"
        self.assertEqual(git("rev-parse", "HEAD", cwd=tree).stdout.strip(), base)
        self.assertEqual(git("branch", "--show-current", cwd=tree).stdout.strip(), "fix/topic")
        self.assertEqual(git("branch", "--list", "fix/topic", cwd=self.source).stdout.strip(), "")
        self.assertEqual(git("branch", "--show-current", cwd=self.source).stdout.strip(), "fix")

    def test_separate_repo_refuses_an_unknown_explicit_base(self) -> None:
        code, output = self.run_aw(
            "new", "proj", "sep", "--separate-repo", "--branch", "fix/topic", "--base", "no-such-base"
        )
        self.assertNotEqual(code, 0, output)
        self.assertFalse((self.wt / "proj" / "sep").exists())
        self.assertEqual(AW.read_borrowers(self.source), [])

    def test_separate_repo_uses_source_head_when_only_branch_is_given(self) -> None:
        (self.source / "file.txt").write_text("local head\n")
        git("commit", "-qam", "advance source head", cwd=self.source)
        head = git("rev-parse", "HEAD", cwd=self.source).stdout.strip()
        code, output = self.run_aw("new", "proj", "sep", "--separate-repo", "--branch", "topic")
        self.assertEqual(code, 0, output)
        tree = self.wt / "proj" / "sep"
        self.assertEqual(git("branch", "--show-current", cwd=tree).stdout.strip(), "topic")
        self.assertEqual(git("rev-parse", "HEAD", cwd=tree).stdout.strip(), head)
        self.assertEqual(git("branch", "--list", "topic", cwd=self.source).stdout, "")

    def test_separate_repo_checkout_failure_leaves_no_clone_or_borrower(self) -> None:
        self.assertEqual(self.run_aw("new", "proj", "keep", "--separate-repo")[0], 0)
        keep = self.wt / "proj" / "keep"
        dest = self.wt / "proj" / "sep"
        real_run = AW.run

        def failed_checkout(args, cwd=None, check=True):
            if args[:2] == ["git", "switch"]:
                return subprocess.CompletedProcess(args, 1, "", "checkout unavailable")
            return real_run(args, cwd=cwd, check=check)

        with mock.patch.object(AW, "run", side_effect=failed_checkout):
            code, output = self.run_aw("new", "proj", "sep", "--separate-repo", "--base", "HEAD")
        self.assertEqual(code, 1, output)
        self.assertFalse(dest.exists())
        self.assertEqual(AW.read_borrowers(self.source), [str(keep)])
        self.assertEqual(self.run_aw("new", "proj", "sep", "--separate-repo", "--base", "HEAD")[0], 0)

    # ------------------------------------------------------------------ removal

    def test_rm_by_path_clears_only_the_removed_shared_clone(self) -> None:
        code, output = self.run_aw("new", "proj", "keep", "--separate-repo")
        self.assertEqual(code, 0, output)
        keep = self.wt / "proj" / "keep"
        for kind in ("git", "jj") if HAVE_JJ else ("git",):
            with self.subTest(kind=kind):
                removed = self.base / "custom" / kind
                relative = os.path.relpath(removed)
                code, output = self.run_aw(
                    "new", "proj", kind, "--separate-repo", "--path", relative
                )
                self.assertEqual(code, 0, output)
                if kind == "jj":
                    subprocess.run(
                        ["jj", "git", "init", "--colocate"], cwd=removed, check=True, capture_output=True
                    )
                self.assertIn(removed, [Path(p).resolve() for p in AW.read_borrowers(self.source)])

                code, output = self.run_aw("rm", relative)
                self.assertEqual(code, 0, output)
                self.assertFalse(removed.exists())
                self.assertEqual(AW.read_borrowers(self.source), [str(keep)])
                self.assertTrue(keep.is_dir())

    def test_rm_reports_an_expected_filesystem_error(self) -> None:
        dest = self.base / "plain-file"
        dest.write_text("keep\n")
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code, _ = self.run_aw("rm", str(dest))
        self.assertEqual(code, 1)
        self.assertIn(str(dest), stderr.getvalue())
        self.assertEqual(dest.read_text(), "keep\n")

    def test_rm_takes_away_the_registration_the_source_keeps(self) -> None:
        self.run_aw("new", "proj", "alpha")
        code, _ = self.run_aw("rm", "proj", "alpha")
        self.assertEqual(code, 0)
        self.assertFalse((self.wt / "proj" / "alpha").exists())
        listing = git("worktree", "list", "--porcelain", cwd=self.source).stdout
        self.assertNotIn(str(self.wt / "proj" / "alpha"), listing)

    def test_rm_uses_fresh_remote_head_without_scanning_all_tracking_refs(self) -> None:
        git("symbolic-ref", "HEAD", "refs/heads/main", cwd=self.origin)
        self.assertEqual(self.run_aw("new", "proj", "quick")[0], 0)
        real_run = AW.run

        def no_expensive_walk(args, cwd=None, check=True, input=None):
            if args[:2] == ["git", "rev-list"]:
                raise AssertionError("walked all remote-tracking refs")
            return real_run(args, cwd=cwd, check=check, input=input)

        with mock.patch.object(AW, "run", side_effect=no_expensive_walk):
            code, output = self.run_aw("rm", "proj", "quick")
        self.assertEqual(code, 0, output)
        self.assertFalse((self.wt / "proj" / "quick").exists())

    def test_rm_refuses_a_tree_holding_work_no_remote_has(self) -> None:
        self.run_aw("new", "proj", "alpha")
        (self.wt / "proj" / "alpha" / "scratch.txt").write_text("mine\n")
        code, _ = self.run_aw("rm", "proj", "alpha")
        self.assertEqual(code, 1)
        self.assertTrue((self.wt / "proj" / "alpha").exists())
        code, _ = self.run_aw("rm", "proj", "alpha", "--force")
        self.assertEqual(code, 0)

    # ------------------------------------------------------------------ what rm refuses
    # Each case below fails when the check is taken out, or blinded in that case's direction.

    def rm_tree(self, *argv: str) -> tuple[int, str]:
        """Run `rm`; stderr, where a refusal goes, joins the output."""
        err = io.StringIO()
        with redirect_stderr(err):
            code, out = self.run_aw("rm", *argv)
        return code, out + err.getvalue()

    def new_tree(self, name: str) -> Path:
        self.assertEqual(self.run_aw("new", "proj", name)[0], 0)
        return self.wt / "proj" / name

    def commit(self, tree: Path, text: str) -> str:
        (tree / "file.txt").write_text(text)
        git("commit", "-qam", text.strip(), cwd=tree)
        return git("rev-parse", "HEAD", cwd=tree).stdout.strip()

    def test_rm_refuses_a_tree_with_a_commit_no_remote_has(self) -> None:
        tree = self.new_tree("alpha")
        self.commit(tree, "unpushed\n")
        code, out = self.rm_tree("proj", "alpha")
        self.assertEqual(code, 1, out)
        self.assertIn("a commit on it is on no remote", out)
        self.assertTrue(tree.exists())

    def test_rm_refuses_a_tree_with_an_edited_tracked_file(self) -> None:
        tree = self.new_tree("alpha")
        (tree / "file.txt").write_text("edited, not committed\n")
        code, out = self.rm_tree("proj", "alpha")
        self.assertEqual(code, 1, out)
        self.assertIn("1 uncommitted paths", out)
        self.assertTrue(tree.exists())

    def test_rm_requires_force_for_an_edited_worktree_whose_source_is_gone(self) -> None:
        clean = self.new_tree("clean")
        code, out = self.rm_tree(str(clean))
        self.assertEqual(code, 0, out)
        self.assertFalse(clean.exists(), out)

        trees = [self.new_tree("orphan-store"), self.new_tree("orphan-source")]
        for tree, lost in zip(trees, (self.source / ".git", self.source), strict=True):
            with self.subTest(lost=lost):
                edited = tree / "file.txt"
                edited.write_text("uncommitted edit\n")
                shutil.rmtree(lost)
                code, out = self.rm_tree(str(tree))
                self.assertTrue(edited.is_file(), out)
                self.assertEqual(edited.read_text(), "uncommitted edit\n")
                self.assertEqual(code, 1, out)
                self.assertIn("cannot read", out)
                self.assertIn("--force", out)

                code, out = self.rm_tree(str(tree), "--force")
                self.assertEqual(code, 0, out)
                self.assertFalse(tree.exists(), out)

    def test_rm_protects_uncommitted_files_on_an_unborn_branch(self) -> None:
        empty = self.base / "empty"
        git("init", "-q", str(empty), cwd=self.base)
        code, out = self.rm_tree(str(empty))
        self.assertEqual(code, 0, out)
        self.assertFalse(empty.exists(), out)

        for staged in (False, True):
            with self.subTest(staged=staged):
                tree = self.base / ("staged" if staged else "untracked")
                git("init", "-q", str(tree), cwd=self.base)
                git("config", "status.showUntrackedFiles", "no", cwd=tree)
                work = tree / "new.txt"
                work.write_text("first draft\n")
                if staged:
                    git("add", "new.txt", cwd=tree)
                code, out = self.rm_tree(str(tree))
                self.assertTrue(work.is_file(), out)
                self.assertEqual(work.read_text(), "first draft\n")
                self.assertEqual(code, 1, out)
                self.assertIn("uncommitted", out)

                code, out = self.rm_tree(str(tree), "--force")
                self.assertEqual(code, 0, out)
                self.assertFalse(tree.exists(), out)

    def test_rm_does_not_treat_a_damaged_branch_ref_as_unborn(self) -> None:
        tree = self.base / "damaged"
        git("init", "-q", str(tree), cwd=self.base)
        git("commit", "--allow-empty", "-qm", "unpushed", cwd=tree)
        ref = git("symbolic-ref", "HEAD", cwd=tree).stdout.strip()
        (tree / ".git" / ref).write_text("damaged ref\n")
        self.assertEqual(git("status", "--porcelain", cwd=tree).stdout, "")

        code, out = self.rm_tree(str(tree))
        self.assertTrue(tree.is_dir(), out)
        self.assertEqual(code, 1, out)
        self.assertIn("cannot read", out)
        self.assertIn("--force", out)

    def test_rm_requires_force_when_a_tree_has_lost_all_git_metadata(self) -> None:
        tree = self.new_tree("orphan")
        edited = tree / "file.txt"
        edited.write_text("uncommitted edit\n")
        shutil.rmtree(self.source)
        (tree / ".git").unlink()

        code, out = self.rm_tree("proj", tree.name)
        self.assertTrue(edited.is_file(), out)
        self.assertEqual(edited.read_text(), "uncommitted edit\n")
        self.assertEqual(code, 1, out)
        self.assertIn("cannot read", out)
        self.assertIn("--force", out)

        code, out = self.rm_tree("proj", tree.name, "--force")
        self.assertEqual(code, 0, out)
        self.assertFalse(tree.exists(), out)

    def test_rm_does_not_read_an_enclosing_checkout_instead_of_the_tree(self) -> None:
        sibling = self.new_tree("sibling")
        tree = self.source / "orphan"
        (tree / ".git").mkdir(parents=True)
        edited = tree / "notes.txt"
        edited.write_text("uncommitted edit\n")
        (self.source / ".git" / "info" / "exclude").write_text("/orphan/\n")

        self.assertEqual(git("rev-parse", "--show-toplevel", cwd=tree).stdout.strip(), str(self.source))
        code, out = self.rm_tree(str(tree))
        self.assertTrue(edited.is_file(), out)
        self.assertEqual(edited.read_text(), "uncommitted edit\n")
        self.assertEqual(code, 1, out)
        self.assertIn("cannot read", out)
        self.assertIn("--force", out)

        code, out = self.rm_tree(str(tree), "--force")
        self.assertEqual(code, 0, out)
        self.assertFalse(tree.exists(), out)
        self.assertIn(str(sibling), git("worktree", "list", "--porcelain", cwd=self.source).stdout)
        self.assertEqual((sibling / "file.txt").read_text(), "one\n")

    def test_an_ignored_file_alone_does_not_stop_rm(self) -> None:
        # Build output. An untracked file still stops rm: test_rm_refuses_a_tree_holding_work_no_remote_has.
        (self.source / ".git" / "info").mkdir(exist_ok=True)
        (self.source / ".git" / "info" / "exclude").write_text("build/\n")
        tree = self.new_tree("alpha")
        (tree / "build").mkdir()
        (tree / "build" / "out.bin").write_text("generated\n")
        code, out = self.rm_tree("proj", "alpha")
        self.assertEqual(code, 0, out)
        self.assertFalse(tree.exists())

    def test_rm_removes_a_tree_whose_commit_only_a_branch_of_another_name_holds(self) -> None:
        # No tracking ref of the tree's own branch, and none of a remote's HEAD, holds the commit:
        # the walk over every remote-tracking ref finds the one that does.
        tree = self.new_tree("alpha")
        held = self.commit(tree, "pushed under another name\n")
        self.commit(tree, "and one more on top\n")
        git("push", "-q", "origin", "HEAD:refs/heads/other", cwd=tree)
        git("switch", "-q", "--detach", held, cwd=tree)
        code, out = self.rm_tree("proj", "alpha")
        self.assertEqual(code, 0, out)
        self.assertFalse(tree.exists())

    def test_rm_removes_a_tree_a_remote_holds_only_under_a_ref_no_local_ref_names(self) -> None:
        # The tracking ref of the tree's branch is stale, since the remote deleted the branch, and the
        # remote holds the commit only under a ref this checkout never fetched, as GitHub keeps
        # refs/pull/<n>/head after a branch goes. The remote has the commit, so rm removes the tree.
        tree = self.new_tree("zeta")
        held = self.commit(tree, "pushed, the branch since deleted\n")
        git("push", "-q", "origin", "zeta", cwd=tree)
        self.commit(tree, "on the pull request\n")
        git("push", "-q", "origin", "HEAD:refs/pull/1/head", cwd=tree)
        git("reset", "-q", "--hard", held, cwd=tree)
        git("update-ref", "-d", "refs/heads/zeta", cwd=self.origin)
        code, out = self.rm_tree("proj", "zeta")
        self.assertEqual(code, 0, out)
        self.assertFalse(tree.exists())

    def test_rm_refuses_a_tree_whose_commit_no_remote_tracking_ref_holds(self) -> None:
        # The other side of that rule, as rm has had it since 2026-12-07: a commit counts as on a
        # remote only when a remote-tracking ref of this checkout holds it too. Pushed to a pull
        # request ref alone, it is in no tracking ref, and rm refuses.
        tree = self.new_tree("theta")
        self.commit(tree, "on a pull request ref only\n")
        git("push", "-q", "origin", "HEAD:refs/pull/2/head", cwd=tree)
        code, out = self.rm_tree("proj", "theta")
        self.assertEqual(code, 1, out)
        self.assertIn("a commit on it is on no remote", out)
        self.assertTrue(tree.exists())

    def test_rm_proves_a_pushed_branch_without_reading_every_advertised_commit(self) -> None:
        # On legion on 2026-12-18 origin advertised 23,241 commits, and no ref of the shared checkout
        # named 5,993 of them. For each one the checkout lacks, git searches every pack, lists the
        # pack directory again (15,892 packs) and searches again: 385 s for one check, and rm made
        # the check twice. A tracking ref the remote still advertises at the same commit is proof
        # enough, so rm needs no list of advertised commits, no walk of every tracking ref, and one
        # reading of the remote.
        other = self.base / "elsewhere"
        git("clone", "-q", "--branch", "main", str(self.origin), str(other), cwd=self.base)
        (other / "file.txt").write_text("never fetched here\n")
        git("commit", "-qam", "a pull request this checkout never fetched", cwd=other)
        git("push", "-q", "origin", "HEAD:refs/pull/3/head", cwd=other)
        tree = self.new_tree("eta")
        self.commit(tree, "pushed work\n")
        git("push", "-q", "origin", "eta", cwd=tree)
        calls: list[tuple[list[str], str | None]] = []
        real_run = AW.run

        def record(
            args: list[str], cwd: Path | None = None, check: bool = True, input: str | None = None
        ) -> subprocess.CompletedProcess[str]:
            calls.append((args, input))
            return real_run(args, cwd=cwd, check=check, input=input)

        with mock.patch.object(AW, "run", side_effect=record):
            code, out = self.rm_tree("proj", "eta")
        self.assertEqual(code, 0, out)
        self.assertFalse(tree.exists())
        self.assertIn("deleted branch eta", out)
        self.assertEqual([args for args, stdin in calls if stdin is not None], [], "rm fed git advertised commits")
        self.assertEqual([args for args, _ in calls if "--remotes" in args], [], "rm walked every tracking ref")
        self.assertEqual(len([args for args, _ in calls if args[:2] == ["git", "ls-remote"]]), 1, out)

    def test_rm_deletes_the_branch_only_when_a_remote_holds_all_of_it(self) -> None:
        self.run_aw("new", "proj", "alpha")
        self.run_aw("rm", "proj", "alpha")
        self.assertEqual(
            git("branch", "--list", "alpha", cwd=self.source).stdout.strip(),
            "",
            "a branch a remote already holds must not be left in the shared checkout",
        )
        self.run_aw("new", "proj", "beta")
        (self.wt / "proj" / "beta" / "file.txt").write_text("two\n")
        git("commit", "-qam", "work", cwd=self.wt / "proj" / "beta")
        self.run_aw("rm", "proj", "beta", "--force")
        self.assertIn(
            "beta",
            git("branch", "--list", "beta", cwd=self.source).stdout,
            "a branch holding work no remote has must be kept",
        )

    def test_rm_deletes_a_pushed_branch_the_source_checkout_s_head_does_not_hold(self) -> None:
        # The shared checkout sits on a branch of its own: its HEAD was a branch
        # last moved on 2026-11-08. A workspace branch with no upstream that a remote holds in full
        # is not merged into that HEAD, so `git branch -d` refuses it, and on 2026-11-21 `rm` kept
        # two such branches of commits that origin/main and origin/INFRA-4830-phase-2 hold.
        git("switch", "-q", "-c", "elsewhere", cwd=self.source)
        self.run_aw("new", "proj", "gamma", "--base", "main")
        tree = self.wt / "proj" / "gamma"
        (tree / "file.txt").write_text("three\n")
        git("commit", "-qam", "pushed work", cwd=tree)
        git("push", "-q", "origin", "gamma", cwd=tree)
        code, out = self.run_aw("rm", "proj", "gamma")
        self.assertEqual(code, 0, out)
        self.assertEqual(
            git("branch", "--list", "gamma", cwd=self.source).stdout.strip(),
            "",
            f"a branch a remote holds in full must go, whatever the source's HEAD is:\n{out}",
        )

    def test_rm_keeps_a_branch_whose_only_remote_copy_is_a_stale_tracking_ref(self) -> None:
        # The remote-tracking refs are this checkout's memory of the remote, not the remote: on
        # 2026-12-07 a branch was pushed, the remote then deleted it, and the checkout still held
        # refs/remotes/origin/<branch>. rm read that ref as "a remote has all of it", deleted the
        # branch, and the next `fetch --prune` left the commit on no ref anywhere.
        self.run_aw("new", "proj", "delta")
        tree = self.wt / "proj" / "delta"
        (tree / "file.txt").write_text("four\n")
        git("commit", "-qam", "pushed then deleted on the remote", cwd=tree)
        tip = git("rev-parse", "HEAD", cwd=tree).stdout.strip()
        git("push", "-q", "origin", "delta", cwd=tree)
        git("update-ref", "-d", "refs/heads/delta", cwd=self.origin)
        self.assertIn(
            "origin/delta", git("branch", "-r", cwd=self.source).stdout,
            "the premise: the checkout still tracks the deleted remote branch",
        )
        code, out = self.run_aw("rm", "proj", "delta")
        self.assertEqual(code, 1, f"a tree whose commits only a stale tracking ref holds is unpushed work:\n{out}")
        self.assertTrue(tree.exists())
        code, out = self.run_aw("rm", "proj", "delta", "--force")
        self.assertEqual(code, 0, out)
        git("fetch", "-q", "--prune", "origin", cwd=self.source)
        self.assertIn(
            "refs/heads/delta",
            git("for-each-ref", "--contains", tip, "--format=%(refname)", cwd=self.source).stdout,
            f"the branch must be kept while no live remote ref holds its tip:\n{out}",
        )

    def test_rm_keeps_the_branch_when_it_cannot_read_the_remote(self) -> None:
        # Unknown is not "pushed": with the remote unreachable, rm cannot know the remote still has
        # the commits, so the branch stays.
        self.run_aw("new", "proj", "epsilon")
        tree = self.wt / "proj" / "epsilon"
        (tree / "file.txt").write_text("five\n")
        git("commit", "-qam", "pushed", cwd=tree)
        git("push", "-q", "origin", "epsilon", cwd=tree)
        git("remote", "set-url", "origin", str(self.base / "no-such-remote.git"), cwd=self.source)
        code, out = self.run_aw("rm", "proj", "epsilon", "--force")
        self.assertEqual(code, 0, out)
        self.assertIn("epsilon", git("branch", "--list", "epsilon", cwd=self.source).stdout, out)
        self.assertIn("cannot read", out)

    def test_the_remote_check_fetches_nothing_into_a_partial_clone(self) -> None:
        # A shared checkout was a blob:none partial clone, and its origin advertised 17,690 refs, most
        # of them pull request commits the clone lacks. On 2026-12-07 rm asked `git cat-file` about
        # every advertised commit; each one the clone lacked started a lazy `git fetch` of its own,
        # about one every 40 s, and rm ran 16 min without ending. A tip the clone lacks bounds
        # nothing, so the check must not fetch it, and must give the answers it gave before.
        git("config", "uploadpack.allowFilter", "true", cwd=self.origin)
        part = self.src / "part"
        git("clone", "-q", "--filter=blob:none", "--branch", "main", f"file://{self.origin}", str(part), cwd=self.base)
        held = git("rev-parse", "HEAD", cwd=part).stdout.strip()
        # Pushed past the clone: origin now advertises a commit the partial clone does not hold.
        git("switch", "-q", "-c", "later", cwd=self.source)
        (self.source / "file.txt").write_text("later\n")
        git("commit", "-qam", "past the partial clone", cwd=self.source)
        git("push", "-q", "origin", "later", cwd=self.source)
        # A commit only a stale tracking ref holds: pushed from the clone, then deleted on origin.
        git("switch", "-q", "-c", "gone", cwd=part)
        (part / "file.txt").write_text("gone\n")
        git("commit", "-qam", "pushed then deleted on the remote", cwd=part)
        stale = git("rev-parse", "HEAD", cwd=part).stdout.strip()
        git("push", "-q", "origin", "gone", cwd=part)
        git("update-ref", "-d", "refs/heads/gone", cwd=self.origin)
        trace = self.base / "git-trace.txt"
        with mock.patch.object(AW, "GIT_ENV", {**GIT_ENV, "GIT_TRACE": str(trace)}):
            held_answer = AW.not_on_a_remote(part, held)
            stale_answer = AW.not_on_a_remote(part, stale)
        lazy = [line for line in trace.read_text().splitlines() if "fetch.negotiationAlgorithm=noop fetch" in line]
        self.assertEqual(lazy, [], "the remote check started a partial clone's lazy fetch")
        self.assertEqual(held_answer, "", "origin's main holds this commit")
        self.assertEqual(
            stale_answer, "a commit on it is on no remote's current refs (a tracking ref that holds it is stale)"
        )

    def test_rm_clears_a_registration_a_plain_deletion_left_behind(self) -> None:
        self.run_aw("new", "proj", "alpha")
        shutil.rmtree(self.wt / "proj" / "alpha")  # what an agent does today
        code, out = self.run_aw("rm", "proj", "alpha")
        self.assertEqual(code, 0)
        self.assertIn("still registered it", out)
        listing = git("worktree", "list", "--porcelain", cwd=self.source).stdout
        self.assertNotIn(str(self.wt / "proj" / "alpha"), listing)

    def test_clearing_one_registration_leaves_another_live_one_alone(self) -> None:
        self.run_aw("new", "proj", "alpha")
        self.run_aw("new", "proj", "beta")
        shutil.rmtree(self.wt / "proj" / "alpha")
        self.run_aw("rm", "proj", "alpha")
        listing = git("worktree", "list", "--porcelain", cwd=self.source).stdout
        self.assertIn(str(self.wt / "proj" / "beta"), listing)

    # ------------------------------------------------------------------ the hazard

    def test_a_tree_whose_source_is_gone_is_named_with_what_to_do(self) -> None:
        self.run_aw("new", "proj", "alpha")
        (self.src / "proj").rename(self.src / "proj-moved")
        code, out = self.run_aw("list")
        self.assertEqual(code, 1)
        self.assertIn("cannot be used", out)
        self.assertIn(str(self.src / "proj"), out)

    def test_list_names_a_missing_borrowed_store_without_a_source_checkout(self) -> None:
        tree = self.wt / "proj" / "borrower"
        tree.mkdir(parents=True)
        git("init", "-q", cwd=tree)
        store = self.base / "removed-mirror.git" / "objects"
        (tree / ".git" / "objects" / "info" / "alternates").write_text(str(store) + "\n")
        code, output = self.run_aw("list", "proj")
        self.assertEqual(code, 1, output)
        self.assertIn(str(store), output)
        self.assertNotIn("borrowed from None", output)

    def test_new_refuses_when_there_is_no_canonical_checkout(self) -> None:
        code, _ = self.run_aw("new", "absent", "alpha")
        self.assertEqual(code, 1)

    def test_new_refuses_to_cut_a_workspace_from_a_workspace(self) -> None:
        self.run_aw("new", "proj", "alpha")
        code, _ = self.run_aw("new", str(self.wt / "proj" / "alpha"), "beta")
        self.assertEqual(code, 1)

    # ------------------------------------------------------------------ jj

    @unittest.skipUnless(HAVE_JJ, "jj is not installed")
    def test_a_colocated_jj_workspace_is_removed_as_a_jj_workspace(self) -> None:
        subprocess.run(
            ["jj", "git", "init", "--colocate"], cwd=self.source, check=True, capture_output=True
        )
        code, _ = self.run_aw("new", "proj", "wsa")
        self.assertEqual(code, 0)
        self.assertEqual(AW.classify(self.wt / "proj" / "wsa")["kind"], "jj-workspace")
        code, _ = self.run_aw("rm", "proj", "wsa")
        self.assertEqual(code, 0)
        workspaces = subprocess.run(
            ["jj", "-R", str(self.source), "workspace", "list"],
            check=True, capture_output=True, text=True,
        ).stdout
        self.assertNotIn("wsa:", workspaces)
        listing = git("worktree", "list", "--porcelain", cwd=self.source).stdout
        self.assertNotIn(str(self.wt / "proj" / "wsa"), listing)


class BranchAndBaseTest(WorkspaceCase):
    """An explicit --branch or --base is honored on every path, or `new` refuses; never ignored.

    On 2026-12-13 `new ctx-memory t6-review-phase --independent --branch feat/review-phase
    --base <commit>` made a clone on `main` and said nothing, and a worker built on the wrong
    base until it noticed (dispatch://INFRA-7449/comment/2600e862-3e77-4fb2-b38f-96a4aacbb32e).
    The jj path dropped both options the same way.
    """

    def setUp(self) -> None:
        super().setUp()
        # A real origin's HEAD names its default branch; `git init --bare` points it at master.
        git("symbolic-ref", "HEAD", "refs/heads/main", cwd=self.origin)
        self.first = git("rev-parse", "HEAD", cwd=self.source).stdout.strip()
        (self.source / "file.txt").write_text("two\n")
        git("commit", "-qam", "second", cwd=self.source)
        git("push", "-q", "origin", "main", cwd=self.source)
        self.main = git("rev-parse", "HEAD", cwd=self.source).stdout.strip()
        # A branch only origin has: the source's own copy is deleted, so a tree that finds it
        # found it on origin.
        git("switch", "-q", "-c", "feat/x", cwd=self.source)
        (self.source / "file.txt").write_text("feature\n")
        git("commit", "-qam", "feature", cwd=self.source)
        git("push", "-q", "origin", "feat/x", cwd=self.source)
        self.feature = git("rev-parse", "HEAD", cwd=self.source).stdout.strip()
        git("switch", "-q", "main", cwd=self.source)
        git("branch", "-q", "-D", "feat/x", cwd=self.source)

    def aw(self, *argv: str) -> tuple[int, str]:
        """Run agent-workspace; stderr, where a refusal goes, joins the output."""
        err = io.StringIO()
        with redirect_stderr(err):
            code, out = self.run_aw(*argv)
        return code, out + err.getvalue()

    def head(self, tree: Path) -> tuple[str, str]:
        """The tree's current branch and the commit it is at."""
        branch = git("rev-parse", "--abbrev-ref", "HEAD", cwd=tree).stdout.strip()
        return branch, git("rev-parse", "HEAD", cwd=tree).stdout.strip()

    def assert_nothing_left(self, dest: Path, out: str) -> None:
        self.assertFalse(dest.exists(), f"a refused workspace left {dest} behind:\n{out}")
        leftovers = list(dest.parent.glob(".agent-workspace-*")) if dest.parent.is_dir() else []
        self.assertEqual(leftovers, [], f"a refused workspace left its scratch clone behind:\n{out}")

    # ------------------------------------------------------------------ --independent

    def test_independent_with_neither_option_clones_origin_s_default_branch(self) -> None:
        # The control: without either option the full clone is what it always was.
        code, out = self.aw("new", "proj", "solo", "--independent")
        self.assertEqual(code, 0, out)
        tree = self.wt / "proj" / "solo"
        self.assertEqual(self.head(tree), ("main", self.main), out)
        self.assertEqual((tree / "file.txt").read_text(), "two\n")
        self.assertTrue(self.object_dirs(tree))

    def test_independent_starts_the_requested_branch_at_an_explicit_sha(self) -> None:
        code, out = self.aw("new", "proj", "solo", "--independent", "--branch", "b", "--base", self.first)
        self.assertEqual(code, 0, out)
        tree = self.wt / "proj" / "solo"
        self.assertEqual(self.head(tree), ("b", self.first), out)
        self.assertEqual((tree / "file.txt").read_text(), "one\n")
        self.assertEqual(git("status", "--porcelain", cwd=tree).stdout, "", "the checkout must be clean")
        self.assertTrue(self.object_dirs(tree))

    def test_independent_resolves_a_base_given_as_origin_x_or_as_x(self) -> None:
        for n, base in enumerate(("origin/feat/x", "feat/x")):
            with self.subTest(base=base):
                name = f"solo-{n}"
                code, out = self.aw("new", "proj", name, "--independent", "--base", base)
                self.assertEqual(code, 0, out)
                # --base alone starts a branch named for the workspace, as the other paths do.
                self.assertEqual(self.head(self.wt / "proj" / name), (name, self.feature), out)

    def test_independent_branch_that_exists_on_origin_tracks_it(self) -> None:
        code, out = self.aw("new", "proj", "solo", "--independent", "--branch", "feat/x")
        self.assertEqual(code, 0, out)
        tree = self.wt / "proj" / "solo"
        self.assertEqual(self.head(tree), ("feat/x", self.feature), out)
        upstream = git("rev-parse", "--abbrev-ref", "feat/x@{upstream}", cwd=tree).stdout.strip()
        self.assertEqual(upstream, "origin/feat/x")

    def test_independent_branch_new_to_origin_starts_at_origin_s_default_branch(self) -> None:
        code, out = self.aw("new", "proj", "solo", "--independent", "--branch", "fresh")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.head(self.wt / "proj" / "solo"), ("fresh", self.main), out)

    def test_independent_fetches_a_base_sha_the_new_clone_lacks(self) -> None:
        # Pushed, then deleted on origin: origin still holds the commit and advertises no ref to it,
        # so a clone does not receive it. A path URL would copy origin's whole object store, so
        # the source names origin by a file:// URL, which clones as a real transport does.
        git("remote", "set-url", "origin", f"file://{self.origin}", cwd=self.source)
        git("switch", "-q", "-c", "gone", cwd=self.source)
        (self.source / "file.txt").write_text("gone\n")
        git("commit", "-qam", "pushed then deleted on the remote", cwd=self.source)
        gone = git("rev-parse", "HEAD", cwd=self.source).stdout.strip()
        git("push", "-q", "origin", "gone", cwd=self.source)
        git("update-ref", "-d", "refs/heads/gone", cwd=self.origin)
        git("switch", "-q", "main", cwd=self.source)
        code, out = self.aw("new", "proj", "solo", "--independent", "--branch", "b", "--base", gone)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.head(self.wt / "proj" / "solo"), ("b", gone), out)

    def test_independent_refuses_a_bad_base_and_leaves_nothing_at_the_path(self) -> None:
        for n, base in enumerate(("no-such-base", "0123456789abcdef0123456789abcdef01234567")):
            with self.subTest(base=base):
                dest = self.wt / "proj" / f"solo-{n}"
                code, out = self.aw("new", "proj", dest.name, "--independent", "--branch", "b", "--base", base)
                self.assertEqual(code, 1, out)
                self.assertIn(base, out)
                self.assert_nothing_left(dest, out)

    # ------------------------------------------------------------------ the git worktree

    def test_worktree_refuses_a_base_an_existing_branch_is_not_at(self) -> None:
        # `git worktree add <path> <branch>` checks out an existing branch as it is, so a --base
        # it does not point at would be dropped.
        git("branch", "old", self.first, cwd=self.source)
        dest = self.wt / "proj" / "wt"
        code, out = self.aw("new", "proj", "wt", "--branch", "old", "--base", "main")
        self.assertEqual(code, 1, out)
        self.assertIn("old", out)
        self.assert_nothing_left(dest, out)
        code, out = self.aw("new", "proj", "wt", "--branch", "old", "--base", self.first)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.head(dest), ("old", self.first), out)

    def test_worktree_checks_out_a_branch_only_origin_has_tracking_it(self) -> None:
        # A worktree made `-b <branch>` from origin's default branch whatever origin held, and two
        # landers who asked for a pull request's branch got a tree on main (reported 2026-12-18).
        # The source's tracking ref goes too, so only origin itself can say the branch exists.
        git("update-ref", "-d", "refs/remotes/origin/feat/x", cwd=self.source)
        code, out = self.aw("new", "proj", "wt", "--branch", "feat/x")
        self.assertEqual(code, 0, out)
        tree = self.wt / "proj" / "wt"
        self.assertEqual(self.head(tree), ("feat/x", self.feature), out)
        upstream = git("rev-parse", "--abbrev-ref", "feat/x@{upstream}", cwd=tree).stdout.strip()
        self.assertEqual(upstream, "origin/feat/x")
        self.assertIn(f"tracking origin/feat/x at {self.feature[:12]}", out)

    def test_worktree_branch_origin_lacks_starts_at_the_default_base(self) -> None:
        # A tracking ref of a branch origin no longer has is no evidence that origin has it.
        git("update-ref", "refs/remotes/origin/gone", self.first, cwd=self.source)
        code, out = self.aw("new", "proj", "wt", "--branch", "gone")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.head(self.wt / "proj" / "wt"), ("gone", self.main), out)

    def test_worktree_refuses_to_guess_when_origin_cannot_be_read(self) -> None:
        # Unknown is not "origin lacks it": a tree on the default branch is the defect itself.
        git("remote", "set-url", "origin", str(self.base / "no-such-remote.git"), cwd=self.source)
        dest = self.wt / "proj" / "wt"
        code, out = self.aw("new", "proj", "wt", "--branch", "feat/x")
        self.assertEqual(code, 1, out)
        self.assertIn("--base", out)
        self.assert_nothing_left(dest, out)
        # With --base the start is named, so origin is not asked.
        code, out = self.aw("new", "proj", "wt", "--branch", "feat/x", "--base", "main")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.head(dest), ("feat/x", self.main), out)

    # ------------------------------------------------------------------ jj

    def jj_source(self) -> None:
        subprocess.run(["jj", "git", "init", "--colocate"], cwd=self.source, check=True, capture_output=True)

    def jj_workspaces(self) -> str:
        return subprocess.run(
            ["jj", "-R", str(self.source), "workspace", "list"], check=True, capture_output=True, text=True
        ).stdout

    @unittest.skipUnless(HAVE_JJ, "jj is not installed")
    def test_jj_workspace_starts_on_the_explicit_base(self) -> None:
        self.jj_source()
        code, out = self.aw("new", "proj", "wsa", "--base", self.first)
        self.assertEqual(code, 0, out)
        parent = subprocess.run(
            ["jj", "-R", str(self.wt / "proj" / "wsa"), "log", "--no-graph", "-r", "@-", "-T", "commit_id"],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        self.assertEqual(parent, self.first, out)
        self.assertEqual((self.wt / "proj" / "wsa" / "file.txt").read_text(), "one\n")

    @unittest.skipUnless(HAVE_JJ, "jj is not installed")
    def test_jj_workspace_refuses_branch_and_says_to_set_a_bookmark(self) -> None:
        self.jj_source()
        dest = self.wt / "proj" / "wsa"
        code, out = self.aw("new", "proj", "wsa", "--branch", "feat/y", "--base", self.first)
        self.assertEqual(code, 1, out)
        self.assertIn("bookmark", out)
        self.assert_nothing_left(dest, out)
        self.assertNotIn("wsa:", self.jj_workspaces())

    @unittest.skipUnless(HAVE_JJ, "jj is not installed")
    def test_jj_workspace_refuses_a_base_jj_cannot_resolve_and_leaves_nothing(self) -> None:
        # `jj workspace add --revision <bad>` makes the workspace, then fails: it left a directory,
        # a git worktree and a workspace entry behind when tried on 2026-12-13.
        self.jj_source()
        dest = self.wt / "proj" / "wsa"
        code, out = self.aw("new", "proj", "wsa", "--base", "no-such-base")
        self.assertEqual(code, 1, out)
        self.assertIn("no-such-base", out)
        self.assert_nothing_left(dest, out)
        self.assertNotIn("wsa:", self.jj_workspaces())
        listing = git("worktree", "list", "--porcelain", cwd=self.source).stdout
        self.assertNotIn(str(dest), listing)


class WorkspaceRootTest(WorkspaceCase):
    """Which root a new tree lands in, and that a tree in the old one keeps working.

    The root filesystem of sami-rocqperf, 495 GiB shared by about a hundred sessions, reached
    about 1 GiB free at 05:19Z on 2026-11-01 from new checkouts alone, so the default root is
    the machine's big disk. Nothing already under ~/.worktrees is moved: `git worktree move`
    across devices fails with `Invalid cross-device link`.
    """

    def setUp(self) -> None:
        super().setUp()
        # The default rule is what is under test, so the override the other tests use is gone.
        os.environ.pop("AGENT_WORKSPACE_ROOT", None)
        self.home = self.base / "home"
        self.legacy = self.home / ".worktrees"
        self.legacy.mkdir(parents=True)
        self.nvme = self.base / "mnt-nvme"
        self.big_disk = self.nvme / USER
        self.big = self.big_disk / "worktrees"
        # A session pod's kept disk; absent unless a case makes it, as on a dev box.
        self.work = self.base / "work"
        old_home, old_nvme, old_work = os.environ.get("HOME"), AW.NVME, AW.WORK
        os.environ["HOME"] = str(self.home)
        AW.NVME = self.nvme
        AW.WORK = self.work

        def restore() -> None:
            AW.NVME = old_nvme
            AW.WORK = old_work
            if old_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = old_home

        self.addCleanup(restore)

    def test_new_lands_on_the_big_disk_when_the_machine_has_one(self) -> None:
        self.big_disk.mkdir(parents=True)
        code, out = self.run_aw("new", "proj", "alpha")
        self.assertEqual(code, 0)
        tree = self.big / "proj" / "alpha"
        self.assertTrue((tree / "file.txt").is_file(), "the tree was not made on the big disk")
        self.assertEqual(out.strip().splitlines()[-1], str(tree), "new must print the path it made")

    def test_new_falls_back_to_the_home_root_without_that_disk(self) -> None:
        self.assertFalse(self.big_disk.exists())
        code, out = self.run_aw("new", "proj", "alpha")
        self.assertEqual(code, 0)
        tree = self.legacy / "proj" / "alpha"
        self.assertTrue((tree / "file.txt").is_file())
        self.assertEqual(out.strip().splitlines()[-1], str(tree))

    def test_new_lands_on_the_kept_work_disk_in_a_session_pod(self) -> None:
        """A session pod's HOME is on its container root, which a restart empties and whose
        ephemeral-storage limit evicts the pod: on 2026-12-24 at 14:56:30Z about 8 trees under
        ~/.worktrees took one past 9920Mi. Its /work survives a restart."""
        self.work.mkdir()
        code, out = self.run_aw("new", "proj", "alpha")
        self.assertEqual(code, 0, out)
        tree = self.work / "worktrees" / "proj" / "alpha"
        self.assertTrue((tree / "file.txt").is_file(), "the tree was not made on /work")
        self.assertEqual(out.strip().splitlines()[-1], str(tree))
        self.assertFalse((self.legacy / "proj").exists(), "a pod wrote a tree to its container root")
        self.assertIn(self.legacy, AW.ws_roots(), "a tree already under ~/.worktrees is no longer found")

    @unittest.skipIf(os.getuid() == 0, "root writes through a mode that denies everyone else")
    def test_a_big_disk_this_user_cannot_write_is_not_used(self) -> None:
        self.big_disk.mkdir(parents=True)
        self.big_disk.chmod(0o500)
        self.addCleanup(self.big_disk.chmod, 0o700)
        code, _ = self.run_aw("new", "proj", "alpha")
        self.assertEqual(code, 0)
        self.assertTrue((self.legacy / "proj" / "alpha" / "file.txt").is_file())

    def test_the_override_still_wins_over_both(self) -> None:
        self.big_disk.mkdir(parents=True)
        os.environ["AGENT_WORKSPACE_ROOT"] = str(self.base / "elsewhere")
        self.assertEqual(AW.ws_roots(), [self.base / "elsewhere"])
        code, _ = self.run_aw("new", "proj", "alpha")
        self.assertEqual(code, 0)
        self.assertTrue((self.base / "elsewhere" / "proj" / "alpha" / "file.txt").is_file())

    def test_list_and_rm_find_a_tree_under_the_legacy_root(self) -> None:
        self.run_aw("new", "proj", "alpha")  # made before the big disk existed
        tree = self.legacy / "proj" / "alpha"
        self.assertTrue(tree.is_dir())
        self.big_disk.mkdir(parents=True)  # from here the big disk is the default
        self.assertEqual(AW.ws_root(), self.big)

        code, out = self.run_aw("list")
        self.assertEqual(code, 0)
        self.assertIn(str(self.legacy / "proj"), out)
        self.assertIn("legacy root", out)

        code, out = self.run_aw("rm", "proj", "alpha")
        self.assertEqual(code, 0, out)
        self.assertFalse(tree.exists(), "rm did not find the tree under the legacy root")
        listing = git("worktree", "list", "--porcelain", cwd=self.source).stdout
        self.assertNotIn(str(tree), listing)

    def test_rm_clears_a_legacy_registration_a_plain_deletion_left_behind(self) -> None:
        self.run_aw("new", "proj", "alpha")
        tree = self.legacy / "proj" / "alpha"
        shutil.rmtree(tree)
        self.big_disk.mkdir(parents=True)
        code, out = self.run_aw("rm", "proj", "alpha")
        self.assertEqual(code, 0, out)
        self.assertIn("still registered it", out)
        listing = git("worktree", "list", "--porcelain", cwd=self.source).stdout
        self.assertNotIn(str(tree), listing)


class BoxWorkspaceRootTest(WorkspaceCase):
    """In an agent box a new workspace must land on a HOST path.

    A box's `$HOME` and `/tmp` are its own disk image and its `/mnt/nvme/<user>` may be its own
    container layer; all of it dies with the container, and a box is given only the host
    directories it was launched with (`AGENTBOX_DIRS`). On 2026-11-04 a session in a box had 7
    workspaces under `~/.worktrees`, every one of them on the box's private disk.
    """

    def setUp(self) -> None:
        super().setUp()
        os.environ.pop("AGENT_WORKSPACE_ROOT", None)
        self.home = self.base / "home"
        self.legacy = self.home / ".worktrees"
        self.legacy.mkdir(parents=True)
        self.nvme = self.base / "mnt-nvme"  # no big disk in this box
        # The box's host directory. agent-workspace calls a path box-private when it is under the
        # box's HOME or /tmp, or on the device / is on (box_private), since a host bind is a mount
        # of its own. So the bound directory is made on a filesystem of its own, /dev/shm, and not
        # under TMPDIR, which is /tmp on a CI runner and another disk only on a dev box.
        shm = Path("/dev/shm")
        if not shm.is_dir() or shm.stat().st_dev == Path("/").stat().st_dev:
            self.fail("needs /dev/shm on a filesystem other than /, to stand for a host bind")
        bind_root = Path(tempfile.mkdtemp(prefix="aw-bind-", dir=shm))
        self.addCleanup(shutil.rmtree, bind_root, ignore_errors=True)
        self.bind = bind_root / "bound-lane"
        self.bind.mkdir()
        old = {k: os.environ.get(k) for k in ("HOME", "AGENTBOX_BOX", "AGENTBOX_DIRS")}
        old_nvme, old_work = AW.NVME, AW.WORK
        os.environ["HOME"] = str(self.home)
        os.environ["AGENTBOX_BOX"] = "agentbox-0123456789ab"
        os.environ["AGENTBOX_DIRS"] = str(self.bind)
        AW.NVME = self.nvme
        AW.WORK = self.base / "work"  # no /work in this box unless a case gives one

        def restore() -> None:
            AW.NVME = old_nvme
            AW.WORK = old_work
            for key, value in old.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

        self.addCleanup(restore)

    def test_a_new_workspace_lands_under_a_bound_dir_not_the_box_s_own_home(self) -> None:
        self.assertEqual(AW.ws_root(), self.bind / "worktrees")
        code, out = self.run_aw("new", "proj", "alpha")
        self.assertEqual(code, 0, out)
        tree = self.bind / "worktrees" / "proj" / "alpha"
        self.assertTrue((tree / "file.txt").is_file(), out)
        self.assertFalse((self.legacy / "proj").exists(), "a box wrote to its own private home")

    def test_a_box_given_work_as_its_dir_walks_that_root_once(self) -> None:
        AW.WORK = self.bind
        roots = AW.ws_roots()
        self.assertEqual(roots.count(self.bind / "worktrees"), 1, roots)
        self.run_aw("new", "proj", "alpha")
        code, listing = self.run_aw("list", "proj")
        self.assertEqual(code, 0, listing)
        self.assertEqual(listing.count("alpha"), 1, listing)

    def test_a_writable_private_work_mount_is_not_a_workspace_default(self) -> None:
        AW.WORK = self.bind  # Writable, and on a device other than the container's root.
        os.environ["AGENTBOX_DIRS"] = ""
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as caught:
            AW.ws_root()
        self.assertEqual(caught.exception.code, 1)
        self.assertIn("no workspace root here is a host path", err.getvalue())
        os.environ["AGENTBOX_DIRS"] = str(self.bind)
        self.assertEqual(AW.ws_root(), self.bind / "worktrees")

    def test_a_bound_dir_that_is_not_a_checkout_is_preferred(self) -> None:
        checkout = self.base / "bound-checkout"
        (checkout / ".git").mkdir(parents=True)
        os.environ["AGENTBOX_DIRS"] = f"{checkout}:{self.bind}"
        self.assertEqual(AW.ws_root(), self.bind / "worktrees")

    def test_a_box_with_no_host_directory_refuses_and_says_what_to_set(self) -> None:
        os.environ["AGENTBOX_DIRS"] = ""
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as caught:
            AW.ws_root()
        self.assertEqual(int(caught.exception.code or 0), 1)
        self.assertIn("AGENT_WORKSPACE_ROOT", err.getvalue())
        self.assertIn("agent box", err.getvalue())

    def test_the_override_is_still_obeyed_in_a_box(self) -> None:
        os.environ["AGENT_WORKSPACE_ROOT"] = str(self.base / "elsewhere")
        self.assertEqual(AW.ws_root(), self.base / "elsewhere")

    def test_a_tree_already_under_the_box_home_is_still_found(self) -> None:
        os.environ["AGENT_WORKSPACE_ROOT"] = str(self.legacy)
        self.run_aw("new", "proj", "alpha")
        os.environ.pop("AGENT_WORKSPACE_ROOT")
        self.assertIn(self.legacy, AW.ws_roots())
        code, listing = self.run_aw("list")
        self.assertEqual(code, 0, listing)
        self.assertIn(str(self.legacy / "proj"), listing)
        self.assertIn("alpha", listing)


class AddLockTest(WorkspaceCase):
    """`rm` takes off the two agent add-locks, wherever it runs, and no other lock.

    shims/git locks every `git worktree add` of an agent session, `agent-workspace new` included,
    and shims/jj locks the git worktree of a `jj workspace add` the git shim did not lock; each
    shim lets a `git worktree remove` past either lock only inside an agent session.
    On 2026-11-01 the root-disk sweep ran `agent-workspace rm` from a systemd unit, where the shim
    sees no session, and git refused nearly every tree an agent had made with `cannot remove a
    locked working tree` (728 of the 871 registrations of one canonical checkout carried it).
    """

    def setUp(self) -> None:
        super().setUp()
        config_env = re.compile(r"GIT_CONFIG_(COUNT|KEY_\d+|VALUE_\d+)")
        outside = {
            k: v for k, v in GIT_ENV.items() if k not in AGENT_MARKERS and not config_env.fullmatch(k)
        }
        # This checkout's shims first, as a session's PATH and the sweep's unit both have them.
        outside["PATH"] = f"{SHIMS}{os.pathsep}{outside['PATH']}"
        outside["GIT_OPTIONAL_LOCKS"] = "0"
        self.outside = outside
        self.inside = {**outside, "OMP_SESSION_ID": "01a00000-0000-7000-8000-000000000000"}

    def aw(self, env: dict[str, str], *argv: str) -> tuple[int, str]:
        """Run agent-workspace with every git it starts seeing `env`; stderr joins the output."""
        err = io.StringIO()
        with mock.patch.object(AW, "GIT_ENV", env), redirect_stderr(err):
            code, out = self.run_aw(*argv)
        return code, out + err.getvalue()

    def locks(self) -> dict[str, str | None]:
        """git's view: each registered tree, and its lock reason (None when it is not locked)."""
        listing = git("worktree", "list", "--porcelain", cwd=self.source).stdout
        regs: dict[str, str | None] = {}
        for block in listing.strip().split("\n\n"):
            lines = block.splitlines()
            path = lines[0].removeprefix("worktree ")
            regs[path] = next((line.removeprefix("locked").strip() for line in lines if line.startswith("locked")), None)
        return regs

    def test_rm_removes_a_tree_an_agent_session_made_from_inside_a_session_or_outside_one(self) -> None:
        for where, env in (("inside", self.inside), ("outside", self.outside)):
            with self.subTest(rm_runs=where):
                tree = self.wt / "proj" / f"made-in-session-rm-{where}"
                code, out = self.aw(self.inside, "new", "proj", tree.name)
                self.assertEqual(code, 0, out)
                self.assertEqual(self.locks()[str(tree)], ADD_LOCK, "shims/git did not lock the add")
                code, out = self.aw(env, "rm", "proj", tree.name)
                self.assertEqual(code, 0, out)
                self.assertFalse(tree.exists())
                self.assertNotIn(str(tree), self.locks(), "the registration and its lock must go with the tree")

    def test_rm_releases_both_agent_add_locks_inside_a_session_and_outside_one(self) -> None:
        for n, (reason, (where, env)) in enumerate(
            (r, e) for r in (ADD_LOCK, JJ_LOCK) for e in (("inside", self.inside), ("outside", self.outside))
        ):
            with self.subTest(reason=reason, rm_runs=where):
                tree = self.wt / "proj" / f"agent-lock-{n}"
                code, out = self.aw(self.outside, "new", "proj", tree.name)
                self.assertEqual(code, 0, out)
                git("worktree", "lock", "--reason", reason, str(tree), cwd=self.source)
                code, out = self.aw(env, "rm", "proj", tree.name)
                self.assertEqual(code, 0, out)
                self.assertFalse(tree.exists())
                self.assertNotIn(str(tree), self.locks())

    def test_rm_leaves_every_other_lock_and_its_tree_inside_a_session_and_outside_one(self) -> None:
        # The second reason names the same issue and is still neither agent add-lock.
        for n, (reason, (where, env)) in enumerate(
            (r, e)
            for r in ("a person is using this tree", "held for the AGENTC-431 review")
            for e in (("inside", self.inside), ("outside", self.outside))
        ):
            with self.subTest(reason=reason, rm_runs=where):
                tree = self.wt / "proj" / f"held-{n}"
                code, out = self.aw(self.outside, "new", "proj", tree.name)
                self.assertEqual(code, 0, out)
                git("worktree", "lock", "--reason", reason, str(tree), cwd=self.source)
                code, out = self.aw(env, "rm", "--force", "proj", tree.name)
                self.assertEqual(code, 1, out)
                self.assertIn("locked", out)
                self.assertTrue((tree / "file.txt").is_file(), "a tree someone else locked was removed")
                self.assertEqual(self.locks()[str(tree)], reason)

    def test_a_removal_git_refuses_leaves_the_add_lock_on(self) -> None:
        # Moved by hand without `git worktree repair`: the registration still names the old path,
        # so git finds no worktree at the new one and removes nothing.
        tree = self.wt / "proj" / "alpha"
        code, out = self.aw(self.inside, "new", "proj", "alpha")
        self.assertEqual(code, 0, out)
        moved = tree.with_name("alpha-moved")
        tree.rename(moved)
        code, out = self.aw(self.outside, "rm", str(moved))
        self.assertEqual(code, 1, out)
        self.assertEqual(self.locks()[str(tree)], ADD_LOCK, "a tree still registered was left unlocked")

    def test_a_removal_git_refuses_puts_the_tree_back(self) -> None:
        # rm moves a tree aside before it removes the registration. When git then refuses, the tree
        # goes back where it was, still registered and still locked.
        tree = self.wt / "proj" / "alpha"
        code, out = self.aw(self.inside, "new", "proj", "alpha")
        self.assertEqual(code, 0, out)
        real_run = AW.run

        def refuse(args, cwd=None, check=True, input=None):
            if args[:3] == ["git", "worktree", "remove"]:
                return subprocess.CompletedProcess(args, 128, "", "fatal: refused for the test\n")
            return real_run(args, cwd=cwd, check=check, input=input)

        with mock.patch.object(AW, "run", side_effect=refuse):
            code, out = self.aw(self.inside, "rm", "proj", "alpha")
        self.assertEqual(code, 1, out)
        self.assertIn("refused for the test", out)
        self.assertTrue((tree / "file.txt").is_file(), f"a tree git refused to deregister was not put back:\n{out}")
        self.assertTrue((tree / ".git").is_file(), out)
        self.assertEqual(self.locks()[str(tree)], ADD_LOCK, out)
        self.assertEqual(list(tree.parent.glob(".agent-workspace-rm.*")), [], out)

    # ------------------------------------------------------------------ a removal cut short
    # Reported 2026-12-19: `agent-workspace rm legion <name>` deleted the directory and left the
    # worktree registered with its add-lock, so `git branch -D` refused the branch the registration
    # still held. One rm had been killed at its caller's 300 s limit while `git worktree remove`
    # deleted a 161 MB tree, which left the directory without its .git file and the registration,
    # lock included, in the source; the next rm took that directory for a plain one, deleted it, and
    # touched nothing else.

    def test_rm_finishes_a_tree_a_killed_removal_left_without_its_git_file(self) -> None:
        for where, env in (("inside", self.inside), ("outside", self.outside)):
            with self.subTest(rm_runs=where):
                tree = self.wt / "proj" / f"cut-short-{where}"
                code, out = self.aw(self.inside, "new", "proj", tree.name)
                self.assertEqual(code, 0, out)
                # What git's delete had reached when it was killed.
                (tree / ".git").unlink()
                self.assertEqual(self.locks()[str(tree)], ADD_LOCK, "the premise: the registration and its lock stay")
                code, out = self.aw(env, "rm", "proj", tree.name)
                self.assertEqual(code, 0, out)
                self.assertFalse(tree.exists(), out)
                self.assertNotIn(str(tree), self.locks(), f"the registration and its lock must go with the tree:\n{out}")
                self.assertEqual(git("branch", "--list", tree.name, cwd=self.source).stdout.strip(), "", out)

    def test_rm_clears_a_locked_registration_and_its_branch_once_the_tree_is_gone(self) -> None:
        for where, env in (("inside", self.inside), ("outside", self.outside)):
            with self.subTest(rm_runs=where):
                tree = self.wt / "proj" / f"gone-{where}"
                code, out = self.aw(self.inside, "new", "proj", tree.name)
                self.assertEqual(code, 0, out)
                shutil.rmtree(tree)
                code, out = self.aw(env, "rm", "proj", tree.name)
                self.assertEqual(code, 0, out)
                self.assertIn("still registered it", out)
                self.assertNotIn(str(tree), self.locks(), out)
                self.assertEqual(
                    git("branch", "--list", tree.name, cwd=self.source).stdout.strip(), "",
                    f"the branch a remote holds in full must go once nothing registers it:\n{out}",
                )

    def test_rm_leaves_a_half_removed_tree_someone_else_locked(self) -> None:
        tree = self.wt / "proj" / "held"
        code, out = self.aw(self.outside, "new", "proj", "held")
        self.assertEqual(code, 0, out)
        git("worktree", "lock", "--reason", "a person is using this tree", str(tree), cwd=self.source)
        (tree / ".git").unlink()
        code, out = self.aw(self.inside, "rm", "proj", "held")
        self.assertEqual(code, 1, out)
        self.assertIn("locked", out)
        self.assertTrue((tree / "file.txt").is_file(), f"a tree someone else locked was removed:\n{out}")
        self.assertEqual(self.locks()[str(tree)], "a person is using this tree", out)

    def test_a_removal_cut_short_while_deleting_files_is_finished_by_the_next_rm(self) -> None:
        tree = self.wt / "proj" / "slow"
        code, out = self.aw(self.inside, "new", "proj", "slow")
        self.assertEqual(code, 0, out)
        (tree / "build").mkdir()
        (tree / "build" / "output").write_text("build output\n")
        (self.source / ".git" / "info").mkdir(exist_ok=True)
        (self.source / ".git" / "info" / "exclude").write_text("build/\n")

        class Killed(BaseException):
            """The caller's time limit, which kills rm wherever it is."""

        real_rmtree = shutil.rmtree
        deleted: list[Path] = []

        def killed_midway(path, *args, **kwargs):
            real_rmtree(path, *args, **kwargs)
            deleted.append(Path(path))
            raise Killed

        with mock.patch.object(AW.shutil, "rmtree", side_effect=killed_midway), self.assertRaises(Killed):
            self.aw(self.inside, "rm", "proj", "slow")
        left = list(tree.parent.glob(".agent-workspace-rm.*"))
        self.assertEqual(len(deleted), 1, "rm deleted no files of its own, so nothing here was cut short")
        self.assertEqual(len(left), 1, "the premise: the delete stopped part way")
        self.assertFalse(tree.exists(), "a removal cut short left a half-deleted tree at the workspace's path")
        self.assertNotIn(str(tree), self.locks(), "the registration must be gone before the slow delete starts")
        self.assertEqual(git("branch", "--list", "slow", cwd=self.source).stdout.strip(), "")
        self.assertFalse((left[0] / "build").exists(), "the premise: some files were deleted")
        self.assertTrue(
            (left[0] / ".git").is_file(),
            "the .git file must go last: without it git in that directory acts on whatever repository holds it",
        )
        code, out = self.aw(self.inside, "list", "proj")
        self.assertIn(left[0].name, out)
        self.assertIn("agent-workspace rm proj slow", out)
        code, out = self.aw(self.inside, "rm", "proj", "slow")
        self.assertEqual(code, 0, out)
        self.assertFalse(left[0].exists(), f"the next rm did not finish the delete:\n{out}")
        self.assertEqual(list(tree.parent.iterdir()), [], out)

    def test_rm_of_the_path_an_rm_moved_aside_finishes_it(self) -> None:
        # The files a cut-short rm left still hold the .git file of a registration that is gone, which
        # rm otherwise refuses without --force: git cannot read such a tree.
        trash = self.wt / "proj" / ".agent-workspace-rm.alpha"
        trash.mkdir(parents=True)
        (trash / ".git").write_text(f"gitdir: {self.source / '.git' / 'worktrees' / 'alpha'}\n")
        (trash / "file.txt").write_text("one\n")
        code, out = self.aw(self.inside, "rm", str(trash))
        self.assertEqual(code, 0, out)
        self.assertFalse(trash.exists(), out)

    def test_rm_asks_for_force_before_it_deletes_a_tree_whose_registration_is_gone(self) -> None:
        # A prune from inside a box deletes the registrations of trees it cannot see. git cannot read
        # such a tree, so rm cannot tell what work it holds, and deletes it only when told to.
        tree = self.wt / "proj" / "pruned"
        code, out = self.aw(self.inside, "new", "proj", "pruned")
        self.assertEqual(code, 0, out)
        (tree / "notes.txt").write_text("uncommitted\n")
        shutil.rmtree(self.source / ".git" / "worktrees" / "pruned")
        code, out = self.aw(self.inside, "rm", "proj", "pruned")
        self.assertEqual(code, 1, out)
        self.assertIn("--force", out)
        self.assertTrue((tree / "notes.txt").is_file(), out)
        code, out = self.aw(self.inside, "rm", "--force", "proj", "pruned")
        self.assertEqual(code, 0, out)
        self.assertFalse(tree.exists(), out)

    # ------------------------------------------------------------------ a jj workspace
    # Reported 2026-12-19: `agent-workspace rm` deleted three jj workspace folders under ~/src/ and left
    # each one's git worktree registration, still locked, and its jj workspace entry, which the session
    # then removed by hand. A folder made with --path is named <repo>-<name> while its workspace is
    # <name>, and rm forgot the workspace named after the folder: jj warns `No such workspace` and
    # exits 0. A folder already deleted lost only its git registration, and by its path not even that.

    def jj_source(self) -> None:
        subprocess.run(["jj", "git", "init", "--colocate"], cwd=self.source, check=True, capture_output=True)

    def jj_names(self) -> list[str]:
        """jj's view: the name of each workspace the source's store has."""
        return subprocess.run(
            ["jj", "-R", str(self.source), "--ignore-working-copy", "workspace", "list", "-T", 'name ++ "\\n"'],
            check=True, capture_output=True, text=True,
        ).stdout.split()

    @unittest.skipUnless(HAVE_JJ, "jj is not installed")
    def test_rm_unregisters_a_jj_workspace_whose_folder_is_not_named_after_it(self) -> None:
        self.jj_source()
        for where, env in (("inside", self.inside), ("outside", self.outside)):
            with self.subTest(rm_runs=where):
                name = f"feat-{where}"
                tree = self.src / f"proj-{name}"
                code, out = self.aw(self.inside, "new", "proj", name, "--path", str(tree))
                self.assertEqual(code, 0, out)
                self.assertEqual(self.locks()[str(tree)], ADD_LOCK, "the premise: new locks the git worktree")
                self.assertIn(name, self.jj_names(), "the premise: the workspace is not named after its folder")
                code, out = self.aw(env, "rm", str(tree))
                self.assertEqual(code, 0, out)
                self.assertFalse(tree.exists(), out)
                self.assertNotIn(name, self.jj_names(), f"the jj workspace must go with its folder:\n{out}")
                self.assertNotIn(str(tree), self.locks(), f"the git registration and its lock must go too:\n{out}")

    @unittest.skipUnless(HAVE_JJ, "jj is not installed")
    def test_rm_unregisters_a_jj_workspace_whose_folder_was_already_deleted(self) -> None:
        self.jj_source()
        for n, (form, (where, env)) in enumerate(
            (f, e) for f in ("name", "path") for e in (("inside", self.inside), ("outside", self.outside))
        ):
            with self.subTest(rm_names_it_by=form, rm_runs=where):
                name = f"gone-{n}"
                if form == "name":
                    tree, new, rm = self.wt / "proj" / name, [], ["proj", name]
                else:
                    tree = self.src / f"proj-{name}"
                    new, rm = ["--path", str(tree)], [str(tree)]
                code, out = self.aw(self.inside, "new", "proj", name, *new)
                self.assertEqual(code, 0, out)
                shutil.rmtree(tree)
                self.assertIn(name, self.jj_names(), "the premise: jj still has the workspace of the deleted folder")
                self.assertEqual(self.locks()[str(tree)], ADD_LOCK, "the premise: git still registers it, locked")
                code, out = self.aw(env, "rm", *rm)
                self.assertEqual(code, 0, out)
                self.assertNotIn(name, self.jj_names(), f"the jj workspace of a deleted folder must go:\n{out}")
                self.assertNotIn(str(tree), self.locks(), f"the git registration of a deleted folder must go:\n{out}")

    @unittest.skipUnless(HAVE_JJ, "jj is not installed")
    def test_rm_refuses_a_jj_workspace_holding_uncommitted_changes_and_changes_nothing(self) -> None:
        self.jj_source()
        tree = self.src / "proj-dirty"
        code, out = self.aw(self.inside, "new", "proj", "dirty", "--path", str(tree))
        self.assertEqual(code, 0, out)
        (tree / "file.txt").write_text("changed\n")
        code, out = self.aw(self.inside, "rm", str(tree))
        self.assertEqual(code, 1, out)
        self.assertIn("uncommitted", out)
        self.assertEqual((tree / "file.txt").read_text(), "changed\n", out)
        self.assertIn("dirty", self.jj_names(), out)
        self.assertEqual(self.locks()[str(tree)], ADD_LOCK, out)

    @unittest.skipUnless(HAVE_JJ, "jj is not installed")
    def test_rm_leaves_a_jj_workspace_whose_git_worktree_someone_else_locked(self) -> None:
        # Named after its folder, so the old forget found it. A forget is not undone when git then
        # refuses the lock, so rm must refuse before it.
        self.jj_source()
        tree = self.wt / "proj" / "held"
        code, out = self.aw(self.inside, "new", "proj", "held")
        self.assertEqual(code, 0, out)
        git("worktree", "unlock", str(tree), cwd=self.source)
        git("worktree", "lock", "--reason", "a person is using this tree", str(tree), cwd=self.source)
        code, out = self.aw(self.inside, "rm", "--force", "proj", "held")
        self.assertEqual(code, 1, out)
        self.assertIn("locked", out)
        self.assertTrue((tree / "file.txt").is_file(), f"a tree someone else locked was removed:\n{out}")
        self.assertIn("held", self.jj_names(), out)
        self.assertEqual(self.locks()[str(tree)], "a person is using this tree", out)

    @unittest.skipUnless(HAVE_JJ, "jj is not installed")
    def test_a_forget_that_fails_or_changes_nothing_puts_the_tree_back_still_registered(self) -> None:
        # The second is what jj answers for a name it does not have: the failure rm missed.
        self.jj_source()
        answers = (("refused", 1, "Error: refused for the test\n"),
                   ("nothing changed", 0, "Warning: No such workspace: alpha\nNothing changed.\n"))
        real_run = AW.run
        for n, (case, rc, stderr) in enumerate(answers):
            with self.subTest(forget=case):
                name = f"alpha-{n}"
                tree = self.wt / "proj" / name
                code, out = self.aw(self.inside, "new", "proj", name)
                self.assertEqual(code, 0, out)

                def forget(args, cwd=None, check=True, input=None):
                    if args[:1] == ["jj"] and "forget" in args:
                        return subprocess.CompletedProcess(args, rc, "", stderr)
                    return real_run(args, cwd=cwd, check=check, input=input)

                with mock.patch.object(AW, "run", side_effect=forget):
                    code, out = self.aw(self.inside, "rm", "proj", name)
                self.assertEqual(code, 1, out)
                self.assertTrue((tree / "file.txt").is_file(), f"a tree jj still has was not put back:\n{out}")
                self.assertIn(name, self.jj_names(), out)
                self.assertEqual(self.locks()[str(tree)], ADD_LOCK, out)
                self.assertEqual(list(tree.parent.glob(".agent-workspace-rm.*")), [], out)

    @unittest.skipUnless(HAVE_JJ, "jj is not installed")
    def test_a_git_refusal_after_the_forget_leaves_the_tree_aside_for_the_next_rm(self) -> None:
        # The forget is not undone, so a tree put back would be the folder of a workspace jj no longer has.
        self.jj_source()
        tree = self.wt / "proj" / "alpha"
        code, out = self.aw(self.inside, "new", "proj", "alpha")
        self.assertEqual(code, 0, out)
        real_run = AW.run

        def refuse(args, cwd=None, check=True, input=None):
            if args[:3] == ["git", "worktree", "remove"]:
                return subprocess.CompletedProcess(args, 128, "", "fatal: refused for the test\n")
            return real_run(args, cwd=cwd, check=check, input=input)

        with mock.patch.object(AW, "run", side_effect=refuse):
            code, out = self.aw(self.inside, "rm", "proj", "alpha")
        self.assertEqual(code, 1, out)
        self.assertIn("refused for the test", out)
        self.assertIn("jj has forgotten its workspace", out)
        self.assertNotIn("alpha", self.jj_names(), out)
        self.assertEqual(self.locks()[str(tree)], ADD_LOCK, out)
        self.assertFalse(tree.exists(), out)
        code, out = self.aw(self.inside, "rm", "proj", "alpha")
        self.assertEqual(code, 0, out)
        self.assertNotIn(str(tree), self.locks(), out)
        self.assertEqual(list(tree.parent.iterdir()), [], out)

    @unittest.skipUnless(HAVE_JJ, "jj is not installed")
    def test_rm_changes_nothing_when_jj_cannot_list_its_workspaces(self) -> None:
        self.jj_source()
        tree = self.src / "proj-unread"
        code, out = self.aw(self.inside, "new", "proj", "unread", "--path", str(tree))
        self.assertEqual(code, 0, out)
        real_run = AW.run

        def unreadable(args, cwd=None, check=True, input=None):
            if args[:1] == ["jj"] and "list" in args:
                return subprocess.CompletedProcess(args, 1, "", "Error: unreadable for the test\n")
            return real_run(args, cwd=cwd, check=check, input=input)

        with mock.patch.object(AW, "run", side_effect=unreadable):
            code, out = self.aw(self.inside, "rm", str(tree))
        self.assertEqual(code, 1, out)
        self.assertIn("Error: unreadable for the test", out)
        self.assertTrue((tree / ".jj").is_dir() and (tree / ".git").is_file(), out)
        self.assertIn("unread", self.jj_names(), out)
        self.assertEqual(self.locks()[str(tree)], ADD_LOCK, out)
        self.assertEqual(list(self.src.glob(AW.TRASH + "*")), [], out)

    @unittest.skipUnless(HAVE_JJ, "jj is not installed")
    def test_rm_leaves_every_other_jj_workspace_alone(self) -> None:
        # jj takes away the git worktree of a reachable workspace it forgets, so a name matched too
        # widely would break another session's tree. The sibling's path starts with the removed one's.
        self.jj_source()
        for gone in (False, True):
            with self.subTest(folder_already_deleted=gone):
                tree, sibling = self.src / f"proj-feat{int(gone)}", self.src / f"proj-feat{int(gone)}-2"
                for path in (tree, sibling):
                    code, out = self.aw(self.inside, "new", "proj", path.name.removeprefix("proj-"), "--path", str(path))
                    self.assertEqual(code, 0, out)
                if gone:
                    shutil.rmtree(tree)
                code, out = self.aw(self.inside, "rm", str(tree))
                self.assertEqual(code, 0, out)
                self.assertNotIn(tree.name.removeprefix("proj-"), self.jj_names(), out)
                self.assertIn(sibling.name.removeprefix("proj-"), self.jj_names(), out)
                self.assertEqual(self.locks()[str(sibling)], ADD_LOCK, out)
                self.assertTrue((sibling / ".git").is_file() and (sibling / ".jj").is_dir(), out)

    @unittest.skipUnless(HAVE_JJ, "jj is not installed")
    def test_rm_finishes_a_jj_workspace_folder_that_lost_its_repo_pointer(self) -> None:
        # `classify` reads a .jj directory without .jj/repo as a jj clone, and rm deleted such a folder
        # as a plain one, which left its jj workspace and its locked git worktree registered.
        self.jj_source()
        tree = self.src / "proj-half"
        code, out = self.aw(self.inside, "new", "proj", "half", "--path", str(tree))
        self.assertEqual(code, 0, out)
        (tree / ".jj" / "repo").unlink()
        code, out = self.aw(self.inside, "rm", "--force", str(tree))
        self.assertEqual(code, 0, out)
        self.assertFalse(tree.exists(), out)
        self.assertNotIn("half", self.jj_names(), f"the jj workspace must go:\n{out}")
        self.assertNotIn(str(tree), self.locks(), f"the git registration and its lock must go:\n{out}")

    @unittest.skipUnless(HAVE_JJ, "jj is not installed")
    def test_rm_refuses_a_jj_workspace_folder_moved_from_where_jj_records_it(self) -> None:
        # jj has no workspace at the new path, and rm took the folder for one jj had forgotten: it
        # deleted it and left the workspace and its locked git worktree, both at the old path.
        self.jj_source()
        made, moved = self.src / "proj-made", self.src / "proj-moved"
        code, out = self.aw(self.inside, "new", "proj", "made", "--path", str(made))
        self.assertEqual(code, 0, out)
        self.assertIn(f"When the work ends: agent-workspace rm {made}\n", out, "a --path tree is removed by its path")
        made.rename(moved)
        code, out = self.aw(self.inside, "rm", "--force", str(moved))
        self.assertEqual(code, 1, out)
        self.assertIn("workspace forget made", out)
        self.assertTrue((moved / "file.txt").is_file(), f"a folder jj still has was removed:\n{out}")
        self.assertIn("made", self.jj_names(), out)
        self.assertEqual(self.locks()[str(made)], ADD_LOCK, out)

    # ------------------------------------------------------------------ a main checkout
    # `scripts/agent-new` and devbox/sami-devbox.md name a tree `rm ~/src/<repo>-<N>`; without its
    # `-<N>` that is the main checkout, which rm deleted once it was clean and pushed, and with it the
    # objects of every tree cut from it (a reviewer reproduced it for INFRA-9309 on 2026-12-19).

    def test_rm_refuses_a_main_checkout_another_worktree_is_registered_in(self) -> None:
        tree = self.wt / "proj" / "alpha"
        code, out = self.aw(self.inside, "new", "proj", "alpha")
        self.assertEqual(code, 0, out)
        for flags in ([], ["--force"]):
            with self.subTest(flags=flags):
                code, out = self.aw(self.inside, "rm", *flags, str(self.source))
                self.assertEqual(code, 1, out)
                self.assertIn(str(tree), out, "the refusal names the trees that depend on the checkout")
                self.assertTrue((self.source / ".git").is_dir() and (self.source / "file.txt").is_file(), out)
                self.assertEqual(list(self.src.glob(AW.TRASH + "*")), [], out)
                self.assertEqual(self.locks()[str(tree)], ADD_LOCK, out)
                self.assertEqual(git("rev-parse", "HEAD", cwd=tree).stdout.strip(),
                                 git("rev-parse", "main", cwd=self.source).stdout.strip(), out)
        code, out = self.aw(self.inside, "rm", "proj", "alpha")
        self.assertEqual(code, 0, f"the worktree itself is still removed as before:\n{out}")
        self.assertNotIn(str(tree), self.locks(), out)

    def test_rm_refuses_a_main_checkout_a_shared_clone_borrows_from(self) -> None:
        clone = self.wt / "proj" / "shared"
        code, out = self.aw(self.inside, "new", "proj", "shared", "--separate-repo")
        self.assertEqual(code, 0, out)
        code, out = self.aw(self.inside, "rm", "--force", str(self.source))
        self.assertEqual(code, 1, out)
        self.assertIn(str(clone.resolve()), out)
        self.assertTrue((self.source / ".git" / "objects").is_dir(), out)

    @unittest.skipUnless(HAVE_JJ, "jj is not installed")
    def test_rm_refuses_a_jj_main_checkout_another_workspace_is_registered_in(self) -> None:
        # A workspace `new` makes has a git worktree too; one added with --no-colocate has none, and
        # only jj knows it.
        self.jj_source()
        for n, how in enumerate(("made by new", "jj only")):
            with self.subTest(workspace=how):
                name = f"wsa-{n}"
                tree = self.wt / "proj" / name
                if n == 0:
                    code, out = self.aw(self.inside, "new", "proj", name)
                    self.assertEqual(code, 0, out)
                else:
                    tree.parent.mkdir(parents=True, exist_ok=True)
                    subprocess.run(["jj", "-R", str(self.source), "workspace", "add", "--no-colocate",
                                    "--name", name, str(tree)], check=True, capture_output=True)
                    self.assertNotIn(str(tree), self.locks(), "the premise: no git worktree")
                code, out = self.aw(self.inside, "rm", "--force", str(self.source))
                self.assertEqual(code, 1, out)
                self.assertIn(str(tree), out)
                self.assertTrue((self.source / ".jj" / "repo").is_dir() and (self.source / ".git").is_dir(), out)
                self.assertIn(name, self.jj_names(), out)
                code, out = self.aw(self.inside, "rm", "proj", name)
                self.assertEqual(code, 0, f"the workspace itself is still removed as before:\n{out}")
                self.assertNotIn(name, self.jj_names(), out)

    def test_rm_still_removes_a_clone_nothing_is_cut_from(self) -> None:
        clone = self.wt / "proj" / "solo"
        code, out = self.aw(self.inside, "new", "proj", "solo", "--independent")
        self.assertEqual(code, 0, out)
        code, out = self.aw(self.inside, "rm", "proj", "solo")
        self.assertEqual(code, 0, out)
        self.assertFalse(clone.exists(), out)


class ObjectBytesTest(WorkspaceCase):
    """A file that vanishes while `du` walks an object store is left out of its size, not fatal.

    Other sessions' git writes each loose object as `objects/<xx>/tmp_obj_*` and renames it, and GNU
    `du` exits 1 for each one it listed and then could not find, after it prints the total. In the
    shared legion clone on 2026-12-19, 2 of 12 runs exited so, and `new` died on it in two sessions.
    A `du` first on the script's PATH plays each case.
    """

    TOTAL_KIB = 62199640

    def setUp(self) -> None:
        super().setUp()
        self.bin.mkdir()
        du = self.bin / "du"
        du.write_text('#!/bin/sh\nd=$(dirname "$0")\ncat "$d/stdout"\ncat "$d/stderr" >&2\nexit "$(cat "$d/code")"\n')
        du.chmod(0o755)
        env = {**AW.GIT_ENV, "PATH": f"{self.bin}{os.pathsep}{AW.GIT_ENV['PATH']}"}
        patcher = mock.patch.object(AW, "GIT_ENV", env)
        patcher.start()
        self.addCleanup(patcher.stop)

    @property
    def bin(self) -> Path:
        return self.base / "fake-bin"

    @property
    def objects(self) -> Path:
        return self.source / ".git" / "objects"

    @property
    def gone(self) -> str:
        """What GNU `du` says of a loose object and a fan-out directory removed while it walked."""
        return (
            f"du: cannot access '{self.objects}/84/tmp_obj_EdYmeo': No such file or directory\n"
            f"du: cannot read directory '{self.objects}/20': No such file or directory\n"
        )

    def fake_du(self, stdout: str, stderr: str, code: int) -> None:
        (self.bin / "stdout").write_text(stdout)
        (self.bin / "stderr").write_text(stderr)
        (self.bin / "code").write_text(f"{code}\n")

    def test_files_gone_during_the_walk_leave_du_total_as_the_size(self) -> None:
        self.fake_du(f"{self.TOTAL_KIB}\t{self.objects}/\n", self.gone, 1)
        self.assertEqual(AW.object_bytes(self.source / ".git"), self.TOTAL_KIB * 1024)

    def test_new_makes_its_tree_while_files_vanish_from_the_source_objects(self) -> None:
        self.fake_du(f"{self.TOTAL_KIB}\t{self.objects}/\n", self.gone, 1)
        code, output = self.run_aw("new", "proj", "alpha")
        self.assertEqual(code, 0, output)
        self.assertIn(f"({AW.human(self.TOTAL_KIB * 1024)} of objects)", output)
        self.assertTrue((self.wt / "proj" / "alpha" / "file.txt").is_file(), output)

    def test_new_checks_out_before_slow_du_and_reports_unknown(self) -> None:
        dest = self.wt / "proj" / "alpha"
        du = self.bin / "du"
        du.write_text(
            '#!/bin/sh\n'
            'test -f "$CHECKOUT/file.txt" || { echo "checkout not ready" >&2; exit 1; }\n'
            'printf "123\\t%s\\n" "$2"\n'
            'exec sleep 10\n'
        )
        with mock.patch.dict(AW.GIT_ENV, {"CHECKOUT": str(dest)}), mock.patch.object(
            AW, "NEW_OBJECT_SIZE_TIMEOUT", 0.25
        ):
            code, output = self.run_aw("new", "proj", "alpha")
        self.assertEqual(code, 0, output)
        self.assertEqual((dest / "file.txt").read_text(), "one\n")
        self.assertIn("UNKNOWN", output)
        self.assertIn("timed out", output)
        self.assertNotIn("123.0 KiB", output)

    def test_any_other_du_failure_still_raises_with_its_stderr(self) -> None:
        total = f"{self.TOTAL_KIB}\t{self.objects}/\n"
        denied = f"du: cannot read directory '{self.objects}/pack': Permission denied\n"
        cases = {
            "another error": (total, denied, 1, "Permission denied"),
            "a vanished file beside another error": (total, self.gone + denied, 1, "Permission denied"),
            "no total": ("", self.gone, 1, "tmp_obj_EdYmeo"),
            "exit 1 with no error named": (total, "", 1, f"exited 1 and printed '{self.TOTAL_KIB}"),
        }
        for name, (stdout, stderr, code, said) in cases.items():
            with self.subTest(name):
                self.fake_du(stdout, stderr, code)
                with self.assertRaisesRegex(subprocess.SubprocessError, re.escape(said)):
                    AW.object_bytes(self.source / ".git")


if __name__ == "__main__":
    unittest.main()
