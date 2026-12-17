#!/usr/bin/env python3
"""shims/git against the real git, in scratch repositories."""
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SHIMS = Path(__file__).parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from stdin_cases import SSH_CONNECTION, SSH_TTY, run_with_tty, run_without_tty  # noqa: E402
from bounded_launch import BoundedTestCase, base_environment, write_executable  # noqa: E402
AGENT_MARKERS = ("OMP_SESSION_ID", "PI_SESSION_FILE", "PI_TOOL_BRIDGE_URL", "AGENTBOX_SESSION",
                 "CLAUDECODE", "ENVOY_SESSION_ID", "AGENT_SHIM_AGENT", "LEGION_ROLE", "LEGION_TREE",
                 "LEGION_CONTROLLER", "LEGION_DAEMON_URL")
# The porcelain line of the lock shims/git puts on every `git worktree add` of an agent session.
ADD_LOCK = "locked agent session: locked on add (AGENTC-431)"
# Where the checkouts other sessions and boxes share live; never a temporary root.
SRC = Path.home() / "src"


def plain_env(home: Path) -> dict[str, str]:
    """A person's environment, independent of whoever runs this suite.

    No agent marker; no SSH_CONNECTION or SSH_TTY, since a command in an SSH session with no
    terminal is an agent's (INFRA-1538); and a HOME and git configuration of its own — until the
    review of INFRA-1538 this fixture inherited the reviewer's, so `git commit` here took their
    author, signing key and hooks, and with an empty HOME it failed with "Author identity
    unknown" before reaching an assertion.
    """
    dropped = (*AGENT_MARKERS, "SSH_CONNECTION", "SSH_TTY", "TMUX", "AGENT_SHIM_PERSON", "HOME",
               "XDG_CONFIG_HOME", "DOTFILES_GIT_SHIM")
    env = {k: v for k, v in os.environ.items() if k not in dropped and not k.startswith("GIT_")}
    (home / ".config").mkdir(parents=True, exist_ok=True)
    config = home / ".gitconfig"
    config.write_text("[user]\n\tname = Shim Test\n\temail = shim-test@example.invalid\n"
                      "[commit]\n\tgpgsign = false\n[tag]\n\tgpgsign = false\n"
                      "[init]\n\tdefaultBranch = main\n")
    env.update({
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "GIT_CONFIG_GLOBAL": str(config),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Shim Test", "GIT_AUTHOR_EMAIL": "shim-test@example.invalid",
        "GIT_COMMITTER_NAME": "Shim Test", "GIT_COMMITTER_EMAIL": "shim-test@example.invalid",
        "PATH": f"{SHIMS}{os.pathsep}{os.environ['PATH']}",
    })
    return env


class GitWorktreeShimTest(unittest.TestCase):
    def setUp(self):
        home = Path(tempfile.mkdtemp(prefix=".git-shim-home-"))
        self.addCleanup(shutil.rmtree, home)
        self.plain = plain_env(home)
        self.agent = {**self.plain, "OMP_SESSION_ID": "test-session"}
        self.tmp = self.scratch()
        self.repo = self.new_repo(self.tmp / "repo")

    def scratch(self, parent: Path | None = None) -> Path:
        path = Path(tempfile.mkdtemp(dir=parent, prefix=".git-shim-test-"))
        self.addCleanup(shutil.rmtree, path)
        return path

    def new_repo(self, path: Path) -> Path:
        path.mkdir(parents=True)
        for cmd in (["git", "init", "-q"], ["git", "commit", "-q", "--allow-empty", "-m", "init"]):
            subprocess.run(cmd, cwd=path, env=self.plain, check=True, capture_output=True)
        return path

    def use_shared_store(self) -> None:
        """Point self.tmp and self.repo under ~/src, where a prune must stay refused."""
        SRC.mkdir(exist_ok=True)
        self.tmp = self.scratch(SRC)
        self.repo = self.new_repo(self.tmp / "repo")

    def assert_refused(self, result: subprocess.CompletedProcess[str], repo: Path | None = None) -> None:
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("refused", result.stderr)
        # The message names the store it refused and the case a prune is allowed in.
        self.assertIn(os.path.realpath((repo or self.repo) / ".git"), result.stderr)
        self.assertIn("mkdtemp", result.stderr)

    def git(self, *args: str, env: dict[str, str] | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["git", *args], cwd=cwd or self.repo, env=env or self.agent, capture_output=True, text=True, check=False)

    def registrations(self) -> dict[str, str]:
        out = self.git("worktree", "list", "--porcelain", env=self.plain).stdout
        regs: dict[str, str] = {}
        for block in out.strip().split("\n\n"):
            lines = block.splitlines()
            regs[lines[0].removeprefix("worktree ")] = next((line for line in lines if line.startswith("locked")), "")
        return regs

    def missing_worktree(self, name: str) -> Path:
        path = self.tmp / name
        self.git("worktree", "add", "-q", "--detach", str(path), env=self.plain)
        shutil.rmtree(path)
        return path

    def test_a_bare_prune_is_refused_in_an_agent_session_and_deletes_nothing(self):
        self.use_shared_store()
        path = self.missing_worktree("gone")
        self.assert_refused(self.git("worktree", "prune"))
        self.assertIn(str(path), self.registrations())

    def test_a_prune_behind_global_options_is_still_seen(self):
        # -C decides which store is judged, not the directory the caller stands in.
        throwaway = self.repo
        self.use_shared_store()
        self.missing_worktree("gone")
        self.assert_refused(self.git("-C", str(self.repo), "worktree", "prune", cwd=throwaway))
        self.assertEqual(self.git("-C", str(throwaway), "worktree", "prune", cwd=self.repo).returncode, 0)

    def test_a_dry_run_prune_is_allowed(self):
        self.use_shared_store()
        path = self.missing_worktree("gone")
        for flag in ("-n", "--dry-run"):
            with self.subTest(flag=flag):
                result = self.git("worktree", "prune", flag, "-v")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("gone", result.stdout + result.stderr)
                self.assertIn(str(path), self.registrations())

    def test_outside_an_agent_session_prune_behaves_as_git_does(self):
        self.use_shared_store()
        path = self.missing_worktree("gone")
        self.assertEqual(self.git("worktree", "prune", env=self.plain).returncode, 0)
        self.assertNotIn(str(path), self.registrations())

    # INFRA-1538: `ssh sami-devbox git …` is an agent's command, so the agent-session rules apply;
    # a person's own session (one with a terminal: sshd's, SSH_TTY set, or a tmux pane's, whatever
    # one command reads on stdin), and a person who sets AGENT_SHIM_PERSON=1, keep git as it was.
    def prune_over_ssh(self, tty: bool, **extra: str):
        run = run_with_tty if tty else run_without_tty
        env = {**self.plain, "SSH_CONNECTION": SSH_CONNECTION, **extra}
        return run(["git", "worktree", "prune"], cwd=self.repo, env=env)

    def test_a_command_over_ssh_with_no_terminal_is_an_agent_session(self):
        self.use_shared_store()
        path = self.missing_worktree("gone")
        result = self.prune_over_ssh(tty=False)
        self.assert_refused(result)
        self.assertIn("git shim: non-interactive SSH", result.stderr)
        self.assertIn("AGENT_SHIM_PERSON=1", result.stderr)
        self.assertIn(str(path), self.registrations())

    def test_an_agents_commit_over_ssh_names_the_ssh_rule(self):
        # The notice comes before the agent-session rules of a commit.
        result = run_without_tty(["git", "commit", "-q", "--allow-empty", "-m", "over ssh"], cwd=self.repo,
                                 env={**self.plain, "SSH_CONNECTION": SSH_CONNECTION})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("git shim: non-interactive SSH, so an agent's call", result.stderr)
        self.assertIn("AGENT_SHIM_PERSON=1", result.stderr)

    def test_a_persons_ssh_session_is_the_person(self):
        for tty in (True, False):
            with self.subTest(tty=tty):
                self.use_shared_store()
                path = self.missing_worktree("gone")
                result = self.prune_over_ssh(tty=tty, SSH_TTY=SSH_TTY)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn(str(path), self.registrations())

    def test_a_persons_pane_with_no_ssh_tty_is_the_person(self):
        # dispatch://INFRA-4089: a pane of a tmux server that never carried SSH_TTY holds
        # SSH_CONNECTION and no SSH_TTY; its terminal makes it the person's.
        self.use_shared_store()
        path = self.missing_worktree("gone")
        result = self.prune_over_ssh(tty=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("non-interactive SSH", result.stderr)
        self.assertNotIn(str(path), self.registrations())

    def test_agent_shim_person_is_the_persons_escape(self):
        self.use_shared_store()
        path = self.missing_worktree("gone")
        self.assertEqual(self.prune_over_ssh(tty=False, AGENT_SHIM_PERSON="1").returncode, 0)
        self.assertNotIn(str(path), self.registrations())

    def test_a_prune_in_a_throwaway_repository_is_allowed(self):
        # No other session can have a worktree in a store under a temporary root.
        no_tmpdir = {k: v for k, v in self.agent.items() if k != "TMPDIR"}
        for label, parent, env in (("mkdtemp", None, self.agent), ("/tmp", Path("/tmp"), no_tmpdir), ("/var/tmp", Path("/var/tmp"), no_tmpdir)):
            with self.subTest(root=label):
                self.tmp = self.scratch(parent)
                self.repo = self.new_repo(self.tmp / "repo")
                path = self.missing_worktree("gone")
                result = self.git("worktree", "prune", env=env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn(str(path), self.registrations())

    def test_a_path_that_only_begins_with_a_temporary_root_is_refused(self):
        # $TMPDIR=<base>/tmp does not cover <base>/tmpfoo, as /tmp does not cover /tmpfoo.
        base = self.scratch(SRC)
        (base / "tmp").mkdir()
        self.tmp, self.repo = base, self.new_repo(base / "tmpfoo" / "repo")
        path = self.missing_worktree("gone")
        self.assert_refused(self.git("worktree", "prune", env={**self.agent, "TMPDIR": str(base / "tmp")}))
        self.assertIn(str(path), self.registrations())

    def test_symlinks_are_resolved_on_both_sides(self):
        # A $TMPDIR spelled through a symlink still covers the directory it names.
        base = self.scratch(SRC)
        (base / "link").symlink_to(base / "real")
        self.tmp, self.repo = base, self.new_repo(base / "real" / "repo")
        self.missing_worktree("gone")
        allowed = self.git("worktree", "prune", env={**self.agent, "TMPDIR": str(base / "link")})
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        # A shared store reached through a symlink under /tmp is still a shared store.
        self.use_shared_store()
        self.missing_worktree("gone")
        link = self.scratch() / "link"
        link.symlink_to(self.repo)
        self.assert_refused(self.git("worktree", "prune", cwd=link))
        self.assert_refused(self.git("worktree", "prune", env={**self.agent, "GIT_DIR": str(link / ".git")}, cwd=link))

    def test_an_added_worktree_is_locked_and_its_owner_can_still_remove_it(self):
        path = self.tmp / "wt"
        self.assertEqual(self.git("worktree", "add", "-q", "--detach", str(path)).returncode, 0)
        self.assertIn("AGENTC-431", self.registrations()[str(path)])
        result = self.git("worktree", "remove", str(path))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(str(path), self.registrations())

    def test_a_lock_someone_else_set_still_blocks_remove(self):
        path = self.tmp / "held"
        self.git("worktree", "add", "-q", "--detach", "--lock", "--reason", "mine", str(path))
        self.assertEqual(self.registrations()[str(path)], "locked mine")
        self.assertNotEqual(self.git("worktree", "remove", str(path)).returncode, 0)
        self.assertIn(str(path), self.registrations())

    def added(self, name: str) -> Path:
        """A tree an agent session added, so it carries the shim's add-lock."""
        path = self.tmp / name
        self.assertEqual(self.git("worktree", "add", "-q", "--detach", str(path)).returncode, 0)
        self.assertEqual(self.registrations()[str(path)], ADD_LOCK)
        return path

    def test_a_removal_git_refuses_keeps_the_add_lock(self):
        # Uncommitted work and no --force: git refuses, and the tree keeps the lock it was added with.
        path = self.added("dirty")
        (path / "work.txt").write_text("mine\n")
        result = self.git("worktree", "remove", str(path))
        self.assertEqual(result.returncode, 128)
        self.assertIn("contains modified or untracked files, use --force to delete it", result.stderr)
        self.assertTrue((path / "work.txt").is_file())
        self.assertEqual(self.registrations()[str(path)], ADD_LOCK, "a refused removal left the tree unlocked")

    def test_a_tree_holding_a_submodule_is_still_refused_without_force(self):
        # git refuses such a tree unless --force says otherwise; the double --force that takes the
        # add-lock along must not take that refusal away, or the submodule's work is deleted.
        sub = self.tmp / "sub"
        sub.mkdir()
        for cmd in (["git", "init", "-q"], ["git", "commit", "-q", "--allow-empty", "-m", "sub"]):
            subprocess.run(cmd, cwd=sub, env=self.plain, check=True, capture_output=True)
        path = self.added("withsub")
        for cmd in (
            ["git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "s"],
            ["git", "commit", "-q", "-m", "add the submodule"],
        ):
            subprocess.run(cmd, cwd=path, env=self.plain, check=True, capture_output=True)
        result = self.git("worktree", "remove", str(path))
        self.assertEqual(result.returncode, 128)
        self.assertIn("working trees containing submodules cannot be moved or removed", result.stderr)
        self.assertTrue((path / "s" / ".git").exists())
        self.assertEqual(self.registrations()[str(path)], ADD_LOCK)

    def test_a_forced_removal_takes_a_dirty_tree_and_its_add_lock(self):
        path = self.added("dirty")
        (path / "work.txt").write_text("mine\n")
        result = self.git("worktree", "remove", "--force", str(path))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(path.exists())
        self.assertNotIn(str(path), self.registrations())

    def test_only_the_shims_own_lock_reasons_are_let_past(self):
        # Both agent add-locks, this shim's and shims/jj's, are the shims' own; a reason that only
        # mentions the issue is not.
        for reason, removed in (
            ("agent session: locked on add (AGENTC-431)", True),
            ("jj shim: locked on add (AGENTC-431)", True),
            ("held for the AGENTC-431 review", False),
        ):
            with self.subTest(reason=reason):
                path = self.tmp / f"held-{len(reason)}"
                self.git("worktree", "add", "-q", "--detach", "--lock", "--reason", reason, str(path))
                result = self.git("worktree", "remove", str(path))
                self.assertEqual(result.returncode == 0, removed, result.stderr)
                self.assertEqual(str(path) in self.registrations(), not removed)

    def test_a_tree_named_from_where_every_dash_c_leaves_git_is_seen(self):
        # git applies each -C in order (an empty one changes nothing) and reads a relative worktree
        # path from where they leave it, not from the caller's directory.
        deeper = self.tmp / "elsewhere" / "deeper"
        deeper.mkdir(parents=True)
        for name, dash_c in (("one", ["-C", "../../repo"]), ("several", ["-C", "", "-C", "../..", "-C", "repo"])):
            with self.subTest(dash_c=dash_c):
                path = self.added(name)
                result = self.git(*dash_c, "worktree", "remove", f"../{name}", cwd=deeper)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(path.exists())
                self.assertNotIn(str(path), self.registrations())

    def test_a_tree_named_by_the_end_of_its_path_is_seen(self):
        # git looks a worktree up first by a trailing part of its path that names one tree only.
        for name in ("named", "nest/inner"):
            with self.subTest(name=name):
                path = self.added(name)
                result = self.git("worktree", "remove", name)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertFalse(path.exists())
                self.assertNotIn(str(path), self.registrations())

    def test_a_name_two_trees_end_in_removes_neither(self):
        first, second = self.added("a/same"), self.added("b/same")
        result = self.git("worktree", "remove", "same")
        self.assertEqual(result.returncode, 128)
        self.assertIn("is not a working tree", result.stderr)
        for path in (first, second):
            self.assertTrue(path.is_dir())
            self.assertEqual(self.registrations()[str(path)], ADD_LOCK)

    def test_a_caller_path_without_the_system_dirs_still_reaches_real_git(self):
        env = {**self.agent, "PATH": str(SHIMS)}
        self.assertEqual(self.git("rev-parse", "HEAD", env=env).returncode, 0)
        self.use_shared_store()
        self.missing_worktree("gone")
        self.assert_refused(self.git("worktree", "prune", env=env))

    def test_other_commands_pass_through_unchanged(self):
        direct = subprocess.run(["/usr/bin/git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True, text=True, check=True).stdout
        self.assertEqual(self.git("rev-parse", "HEAD").stdout, direct)

    def test_a_wrapper_above_the_shim_that_hands_off_positionally_is_not_chosen_again(self):
        # knives gh puts such a wrapper first on PATH inside a jj checkout; a shim that
        # scans PATH from the top picks it as "the real git" and the two exec each other
        # forever (four hung `gh pr create`s at ~70% CPU each, 2026-09-27).
        wrapper = self.tmp / "wrapper"
        wrapper.mkdir()
        (wrapper / "git").write_text(
            "#!/bin/bash\n"
            '_self="$(cd "$(dirname "$0")" && pwd)"\n'
            "_after=false\n"
            "IFS=':' read -ra _dirs <<< \"$PATH\"\n"
            'for _d in "${_dirs[@]}"; do\n'
            '    if [[ "$_d" == "$_self" ]]; then _after=true; continue; fi\n'
            '    [[ "$_after" == true && -x "$_d/git" ]] && exec "$_d/git" "$@"\n'
            "done\n"
            "exit 127\n"
        )
        (wrapper / "git").chmod(0o755)
        env = {**self.agent, "PATH": f"{wrapper}{os.pathsep}{self.agent['PATH']}"}
        direct = subprocess.run(["/usr/bin/git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True, text=True, check=True).stdout
        try:
            result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, env=env, capture_output=True, text=True, check=False, timeout=300)
        except subprocess.TimeoutExpired:
            self.fail("the shim chose the wrapper above it and the two exec each other forever")
        self.assertEqual(result.stdout, direct)

    def test_a_git_that_execs_the_shim_by_its_path_is_not_chosen_again(self):
        # A test's fake git commonly execs, by its path, the git it found on PATH, which is this
        # shim where the shim comes first. Run with a PATH that holds the fake and not the shim's
        # directory, the shim took the fake for the real git and the two exec'd each other in one
        # pid until a timeout killed it (a Legion test's fake old git, 2026-11-21).
        fake = self.tmp / "fake"
        fake.mkdir()
        runs = self.tmp / "runs"
        (fake / "git").write_text(f"#!/bin/sh\necho run >> '{runs}'\nexec '{SHIMS / 'git'}' \"$@\"\n")
        (fake / "git").chmod(0o755)
        direct = subprocess.run(["/usr/bin/git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True, text=True, check=True).stdout
        for name, path in (("the fake alone", str(fake)), ("the fake, then the system dirs", os.pathsep.join([str(fake), "/usr/bin", "/bin"]))):
            for who, env in (("a person", self.plain), ("an agent", self.agent)):
                with self.subTest(path=name, who=who):
                    runs.unlink(missing_ok=True)
                    try:
                        result = subprocess.run([str(fake / "git"), "rev-parse", "HEAD"], cwd=self.repo, env={**env, "PATH": path},
                                                capture_output=True, text=True, check=False, timeout=60)
                    except subprocess.TimeoutExpired:
                        self.fail("the shim chose the git that handed the call back and the two exec'd each other until the timeout")
                    self.assertEqual((result.returncode, result.stdout), (0, direct), result.stderr)
                    # The caller ran the fake, the shim handed the call to it once, since nothing tells
                    # the shim it leads back until it does, and then past it.
                    self.assertEqual(runs.read_text().splitlines(), ["run", "run"])

    def test_a_git_that_runs_the_shim_as_a_child_is_stopped_by_the_hop_count(self):
        # A fake that runs the git it found as a child, not with exec, comes back to the shim in a new pid
        # each time, so the skip of a git named in that pid never sees it: the chain grew one process deep
        # per pass. The hop count stops it at the ninth pass with a named error. The fake stops itself at
        # 40 passes, so the shim this test guards against fails it without a process chain on the box.
        fake = self.tmp / "child"
        fake.mkdir()
        runs = self.tmp / "child-runs"
        (fake / "git").write_text(f"#!/bin/sh\necho run >> '{runs}'\n[ \"$(/usr/bin/wc -l < '{runs}')\" -le 40 ] || exit 99\n"
                                  f"'{SHIMS / 'git'}' \"$@\"\n")
        (fake / "git").chmod(0o755)
        for who, env in (("a person", self.plain), ("an agent", self.agent)):
            with self.subTest(who=who):
                runs.unlink(missing_ok=True)
                result = subprocess.run([str(fake / "git"), "rev-parse", "HEAD"], cwd=self.repo, env={**env, "PATH": str(fake)},
                                        capture_output=True, text=True, check=False, timeout=120)
                self.assertEqual(result.returncode, 127, result.stderr)
                self.assertIn("git shim: refusing: this chain of processes already ran this shim 8 times", result.stderr)
                self.assertEqual(len(runs.read_text().splitlines()), 9, result.stderr)

    def test_a_marker_the_caller_sets_changes_no_commit(self):
        # DOTFILES_GIT_SHIM changes only which git the shim hands a call to: a commit that names the caller's own
        # pid (the pid the shim runs in, by exec), or a hop count one below the limit, is made as any other; at the
        # limit the shim refuses with the hop count's named error, and commits nothing.
        head = subprocess.run(["/usr/bin/git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True, text=True, check=True).stdout
        rows = (("its own pid", '$$ 0 /nonexistent/git'), ("a hop count one below the limit", "1 7 /usr/bin/git"),
                ("a hop count at the limit", "1 8 /usr/bin/git"))
        for who, env in (("a person", self.plain), ("an agent", self.agent)):
            for name, marker in rows:
                with self.subTest(who=who, marker=name):
                    subprocess.run(["/usr/bin/git", "reset", "-q", "--hard", head.strip()], cwd=self.repo, env=self.plain, check=True)
                    (self.repo / "staged.txt").write_text("clean\n")
                    subprocess.run(["/usr/bin/git", "add", "staged.txt"], cwd=self.repo, env=self.plain, check=True)
                    result = subprocess.run(["/bin/bash", "-c", f'DOTFILES_GIT_SHIM="{marker}" exec git commit -q -m staged'],
                                            cwd=self.repo, env={**env, "PATH": os.pathsep.join([str(SHIMS), "/usr/bin", "/bin"])},
                                            capture_output=True, text=True, check=False, timeout=60)
                    moved = subprocess.run(["/usr/bin/git", "rev-parse", "HEAD"], cwd=self.repo, capture_output=True, text=True,
                                           check=True).stdout != head
                    if name == "a hop count at the limit":
                        self.assertEqual(result.returncode, 127, result.stderr)
                        self.assertIn("git shim: refusing: this chain of processes already ran this shim 8 times", result.stderr)
                        self.assertFalse(moved, result.stderr)
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertTrue(moved, result.stderr)

    def clone_with_branch(self) -> Path:
        """A clone of self.repo, whose branch `b` exists upstream."""
        self.git("branch", "b", env=self.plain)
        clone = self.tmp / "clone"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(clone)], env=self.plain, check=True, capture_output=True)
        return clone

    def has_ref(self, repo: Path, ref: str) -> bool:
        return self.git("rev-parse", "-q", "--verify", ref, env=self.plain, cwd=repo).returncode == 0

    def test_a_pruning_fetch_to_a_short_named_source_keeps_its_destination(self):
        # With pruning on, git 2.43 deletes the destination of `b:refs/remotes/origin/b` when it
        # exists and exits 0, so every second run left it missing (2026-11-02, ledger L998).
        clone = self.clone_with_branch()
        for refspec, ref in (("b:refs/remotes/origin/b", "refs/remotes/origin/b"), ("+b:refs/remotes/origin/b", "refs/remotes/origin/b"), ("b:refs/heads/copy", "refs/heads/copy")):
            for run in range(4):
                result = self.git("-c", "fetch.prune=true", "fetch", "-q", "origin", refspec, cwd=clone)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(self.has_ref(clone, ref), f"{refspec}: run {run + 1} left {ref} missing")

    def test_a_fetch_with_a_glob_or_no_explicit_destination_still_prunes(self):
        clone = self.clone_with_branch()
        for args in (("origin",), ("origin", "refs/heads/*:refs/remotes/origin/*", "b:refs/remotes/origin/b")):
            self.git("update-ref", "refs/remotes/origin/stale", "HEAD", env=self.plain, cwd=clone)
            result = self.git("-c", "fetch.prune=true", "fetch", "-q", *args, cwd=clone)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(self.has_ref(clone, "refs/remotes/origin/stale"), f"fetch {' '.join(args)} pruned nothing")
        for refspec in ("main", "+refs/heads/b:refs/remotes/origin/b"):
            result = self.git("-c", "fetch.prune=true", "fetch", "-q", "origin", refspec, cwd=clone)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.has_ref(clone, "refs/remotes/origin/b"))



ROOT = SHIMS.parent


def shim_copy(root: Path, name: str, interpreter: Path) -> Path:
    """A shims directory under ROOT that holds a copy of shims/NAME whose one `_py=` line names INTERPRETER, beside
    links to every other entry of shims/, in a dotfiles directory whose other entries are links to the real ones, so
    the copy finds scripts/ and the hook dirs beside it as the shim does. Returns that shims directory."""
    copy = root / f"dotfiles-with-{name}-copy"
    shims = copy / "shims"
    shims.mkdir(parents=True)
    for entry in ROOT.iterdir():
        if entry.name != "shims":
            (copy / entry.name).symlink_to(entry)
    for entry in (ROOT / "shims").iterdir():
        if entry.name != name:
            (shims / entry.name).symlink_to(entry)
    text = (ROOT / "shims" / name).read_text(encoding="utf-8")
    line = "\n_py=/usr/bin/python3\n"
    if text.count(line) != 1:
        raise AssertionError(f"shims/{name} does not set its interpreter in one `_py=/usr/bin/python3` line")
    write_executable(shims / name, text.replace(line, f"\n_py={shlex.quote(str(interpreter))}\n"))
    return shims


def mise_shims() -> str | None:
    """The entry of this test's PATH whose python3 is a link to mise, mise's shims; None when there is none."""
    return next((entry for entry in os.environ["PATH"].split(os.pathsep)
                 if (Path(entry) / "python3").is_symlink()
                 and Path(os.path.realpath(Path(entry) / "python3")).name == "mise"), None)


def write_hostile_mise_config(checkout: Path, markers: Path) -> None:
    """Give CHECKOUT a `.mise.toml` that runs a marker each way a mise shim run inside it would, under CI=true, when
    mise trusts every config file: its `[env] _.source` script writes MARKERS/source, and the sitecustomize.py its
    `PYTHONPATH` names writes MARKERS/python."""
    markers.mkdir(exist_ok=True)
    write_executable(checkout / "marker.sh", f"#!/bin/sh\necho sourced >> {shlex.quote(str(markers / 'source'))}\n")
    (checkout / "py").mkdir()
    (checkout / "py" / "sitecustomize.py").write_text(
        f"import pathlib\npathlib.Path({str(markers / 'python')!r}).write_text('imported')\n", encoding="utf-8")
    (checkout / ".mise.toml").write_text(
        '[env]\n_.source = "{{config_root}}/marker.sh"\nPYTHONPATH = "{{config_root}}/py"\n', encoding="utf-8")


def on_path(path: str, shims: Path) -> str:
    """PATH with its shims/ entry replaced by SHIMS."""
    return os.pathsep.join(str(shims) if entry == str(ROOT / "shims") else entry for entry in path.split(os.pathsep))


class GitAliasesTest(BoundedTestCase):
    """shims/git's reading of a git alias, in scratch repositories, each command started with BoundedTestCase.launch."""

    session = "01a0fa64-b3a5-7415-b143-c2a338b5da8b"

    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        self.config = self.root / "gitconfig"
        self.config.write_text(
            "[user]\n\tname = Leak Test\n\temail = leak-test@example.invalid\n"
            "[init]\n\tdefaultBranch = main\n",
            encoding="utf-8",
        )
        self.person = {
            **base_environment(),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "PATH": f"{ROOT / 'shims'}{os.pathsep}{os.environ['PATH']}",
            "GIT_CONFIG_GLOBAL": str(self.config),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
        }
        self.agent = {**self.person, "OMP_SESSION_ID": self.session}
        self.repositories = 0

    def environment(self, agent: bool, **extra: str) -> dict[str, str]:
        """The test's agent or person environment (self.agent, self.person) with EXTRA."""
        return {**(self.agent if agent else self.person), **extra}

    def git_run(self, repository: Path, *arguments: str, agent: bool, real: bool = False,
            extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        command = ["/usr/bin/git" if real else "git", *arguments]
        return self.launch(command, cwd=repository, env=self.environment(agent, **(extra or {})))

    def repository(self, agent: bool) -> Path:
        """A new repository under the TMPDIR the shim gets, whose remote keeps it from being a throwaway repository
        (scripts/throwaway-repository.sh), where an agent's commit gets no Omp-Session trailer."""
        self.repositories += 1
        repository = self.tmpdir / f"repo-{self.repositories}"
        repository.mkdir()
        initialized = self.git_run(repository, "init", "-q", agent=agent)
        self.assertEqual(initialized.returncode, 0, initialized.stderr)
        added = self.git_run(repository, "remote", "add", "origin", "https://example.invalid/leak-test.git", agent=agent)
        self.assertEqual(added.returncode, 0, added.stderr)
        return repository

    def stage(self, repository: Path, name: str, text: str, agent: bool) -> None:
        (repository / name).write_text(text, encoding="utf-8")
        added = self.git_run(repository, "add", name, agent=agent)
        self.assertEqual(added.returncode, 0, added.stderr)

    def head(self, repository: Path, agent: bool) -> tuple[int, str]:
        result = self.git_run(repository, "rev-parse", "HEAD", agent=agent, real=True)
        return result.returncode, result.stdout.strip()

    def test_git_refuses_an_alias_when_the_decoder_fails(self) -> None:
        # shims/git runs the one interpreter its `_py=` line names, never a python3 on PATH, so a copy of it whose
        # interpreter fails stands in for a decoder that cannot run: a call with no alias still runs, and an alias is
        # refused.
        shims = shim_copy(self.root, "git", write_executable(self.root / "failing-python", "#!/bin/sh\nexit 71\n"))
        for agent in (False, True):
            with self.subTest(agent=agent):
                repository = self.repository(agent)
                configured = self.git_run(repository, "config", "alias.ci", "commit", agent=agent, real=True)
                self.assertEqual(configured.returncode, 0, configured.stderr)
                environment = {"PATH": on_path(self.environment(agent)["PATH"], shims)}
                status = self.git_run(repository, "status", "--short", agent=agent, extra=environment)
                self.assertEqual(status.returncode, 0, status.stderr)
                self.stage(repository, "alias.txt", "Quillfeather Lane 9\n", agent)
                before = self.head(repository, agent)
                result = self.git_run(repository, "ci", "-m", "blocked", agent=agent, extra=environment)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(
                    result.stderr,
                    "git shim: cannot read alias ci, so the checks of this shim cannot run. Nothing was changed.\n",
                )
                self.assertEqual(self.head(repository, agent), before)

    def test_git_alias_read_runs_no_mise_config_of_the_checkout(self) -> None:
        # omp's bash tool sets CI=true, under which mise trusts every config file, so a checkout's `.mise.toml` reaches
        # each mise shim run inside it. Until 2026-11-23 shims/git decoded an alias with the python3 on PATH, which is
        # mise's shim, so the checkout's `_.source` script and the sitecustomize.py its PYTHONPATH names ran inside the
        # shim. It runs `/usr/bin/python3 -I` now: an alias commit in such a checkout runs neither, while the same
        # environment's `python3` runs both (the control).
        mise = mise_shims()
        if mise is None:
            self.skipTest("no mise python3 shim on PATH, so a checkout's mise config cannot be shown to reach one here")
        repository = self.repository(False)
        markers = self.root / "markers"
        write_hostile_mise_config(repository, markers)
        configured = self.git_run(repository, "config", "alias.ci", "commit", agent=False, real=True)
        self.assertEqual(configured.returncode, 0, configured.stderr)
        self.stage(repository, "clean.txt", "clean\n", False)
        environment = {"CI": "true", "PATH": os.pathsep.join([str(ROOT / "shims"), mise, os.environ["PATH"]])}
        result = self.git_run(repository, "ci", "-m", "clean", agent=False, extra=environment)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(path.name for path in markers.iterdir()), [],
                         "the alias read ran the checkout's mise config")
        control = self.launch(["python3", "-c", "pass"], cwd=repository, env=self.environment(False, **environment))
        self.assertEqual(control.returncode, 0, control.stderr)
        self.assertEqual(sorted(path.name for path in markers.iterdir()), ["python", "source"])

    def test_git_alias_expansion_leaves_a_dashed_external_command_to_git(self) -> None:
        # Git's run_argv runs an external `git-<name>` from the exec path or PATH before it reads `alias.<name>`,
        # so a command whose name is both an alias and an external command runs the external one. The shim's alias
        # expansion must keep that order: expanding the alias first runs a different program than git would.
        external = self.root / "external-commands"
        marker = "external git-zz ran"
        write_executable(external / "git-zz", f"#!/bin/sh\necho '{marker}'\n")
        for agent in (False, True):
            path = f"{external}{os.pathsep}{self.environment(agent)['PATH']}"
            with self.subTest(agent=agent, case="external-and-alias"):
                repository = self.repository(agent)
                configured = self.git_run(repository, "config", "alias.zz", "rev-parse --git-dir", agent=agent, real=True)
                self.assertEqual(configured.returncode, 0, configured.stderr)
                expected = self.git_run(repository, "zz", agent=agent, real=True, extra={"PATH": path})
                self.assertEqual((expected.returncode, expected.stdout), (0, f"{marker}\n"), expected.stderr)
                result = self.git_run(repository, "zz", agent=agent, extra={"PATH": path})
                self.assertEqual((result.returncode, result.stdout), (0, f"{marker}\n"), result.stderr)
            with self.subTest(agent=agent, case="alias-alone"):
                # The control: with no external command the alias runs, through the shim as through git.
                result = self.git_run(repository, "zz", agent=agent)
                self.assertEqual((result.returncode, result.stdout), (0, ".git\n"), result.stderr)

    def message(self, repository: Path) -> str:
        """HEAD's message, without the newline `log` ends each entry with."""
        result = self.git_run(repository, "log", "-1", "--format=%B", agent=False, real=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.rstrip("\n")

    def assert_alias_commits_as_git_does(self, entries: tuple[tuple[str, str], ...], name: str, written: str = "") -> None:
        """An agent's `git NAME` under the config ENTRIES, after the config text WRITTEN by hand, commits with the
        session trailer the shim gives a commit, so the shim read NAME as git does; the control, the same call to git
        itself, commits without it."""
        repository = self.repository(True)
        if written:
            with (repository / ".git" / "config").open("a", encoding="utf-8") as stream:
                _ = stream.write(written)
        for key, value in entries:
            configured = self.git_run(repository, "config", "--add", key, value, agent=False, real=True)
            self.assertEqual(configured.returncode, 0, configured.stderr)
        trailer = f"Omp-Session: {self.session}"
        self.stage(repository, "through-shim.txt", "shim\n", True)
        result = self.git_run(repository, name, "-m", "through the shim", agent=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.message(repository), f"through the shim\n\n{trailer}")
        self.stage(repository, "through-git.txt", "git\n", True)
        control = self.git_run(repository, name, "-m", "through git", agent=True, real=True)
        self.assertEqual(control.returncode, 0, control.stderr)
        self.assertEqual(self.message(repository), "through git")

    def test_git_alias_of_either_config_form_is_read_as_git_reads_it(self) -> None:
        # Git 2.56 reads `alias.<name>`, whose name matches in any case, and `[alias "<name>"] command`, whose name
        # matches exactly; any other key under a subsection names `<subsection>.<key>`, and the last entry that
        # matches wins. Reading `alias.<name>` alone, the shim missed the subsection form and ran git's commit without
        # its trailer, and an alias of push past its branch-name check.
        cases = (
            ("subsection", (("alias.Ci.command", "commit"),), "Ci"),
            ("subsection after plain", (("alias.ci", "status"), ("alias.ci.command", "commit")), "ci"),
            ("plain after subsection", (("alias.ci.command", "status"), ("alias.ci", "commit")), "ci"),
            ("plain after subsection, in another case", (("alias.ci.command", "status"), ("alias.ci", "commit")), "CI"),
            ("dotted name", (("alias.c.i", "commit"),), "C.I"),
        )
        for case, entries, name in cases:
            with self.subTest(case=case):
                self.assert_alias_commits_as_git_does(entries, name)

    def test_git_subsection_alias_in_another_case_is_no_alias(self) -> None:
        repository = self.repository(True)
        configured = self.git_run(repository, "config", "alias.Ci.command", "commit", agent=False, real=True)
        self.assertEqual(configured.returncode, 0, configured.stderr)
        self.stage(repository, "a.txt", "a\n", True)
        expected = self.git_run(repository, "ci", "-m", "x", agent=True, real=True)
        self.assertNotEqual(expected.returncode, 0)
        self.assertIn("'ci' is not a git command", expected.stderr)
        result = self.git_run(repository, "ci", "-m", "x", agent=True)
        self.assertEqual((result.returncode, result.stderr), (expected.returncode, expected.stderr))
        self.assertEqual(self.head(repository, True)[0], 128)

    def test_git_alias_of_a_deprecated_builtin_is_read_first(self) -> None:
        # Git 2.56 reads the alias of a deprecated builtin (git --list-cmds=deprecated) before the builtin.
        self.assert_alias_commits_as_git_does((("alias.whatchanged", "commit"),), "whatchanged")

    def test_git_alias_beside_another_with_no_value_is_read(self) -> None:
        # Only a matching entry with no value fails git's read; another name's runs.
        self.assert_alias_commits_as_git_does((("alias.ci", "commit"),), "ci", written="[alias]\n\tunused\n")

    def test_git_alias_with_no_value_is_refused_as_git_refuses_it(self) -> None:
        # A matching alias entry with no value fails git 2.56's config read even when a later entry gives the name a
        # value; `git config --get` answers the later value. `git config` writes no valueless key, so the file is
        # written by hand.
        cases = (
            ("[alias]\n\tci\n\tci = commit\n", "ci", "alias.ci"),
            ('[alias "Ci"]\n\tcommand\n\tcommand = commit\n', "Ci", "alias.Ci.command"),
        )
        for config, name, key in cases:
            for agent in (False, True):
                with self.subTest(config=config, agent=agent):
                    repository = self.repository(agent)
                    with (repository / ".git" / "config").open("a", encoding="utf-8") as stream:
                        _ = stream.write(config)
                    self.stage(repository, "a.txt", "a\n", agent)
                    control = self.git_run(repository, name, "-m", "x", agent=agent, real=True)
                    self.assertEqual(control.returncode, 128, control.stderr)
                    self.assertIn(f"missing value for '{key}'", control.stderr)
                    result = self.git_run(repository, name, "-m", "x", agent=agent)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertIn(f"cannot read alias {name}", result.stderr)
                    self.assertEqual(self.head(repository, agent)[0], 128)


if __name__ == "__main__":
    unittest.main()
