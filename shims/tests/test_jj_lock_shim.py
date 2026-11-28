#!/usr/bin/env python3
"""shims/jj against the real jj, in scratch colocated repositories."""
import os
import re
import signal
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from bounded_launch import BoundedTestCase, base_environment

SHIMS = Path(__file__).parents[1]
SESSION = "01a0fa64-b3a5-7415-b143-c2a338b5da8b"
# The reason shims/jj gives git for the lock of each worktree `jj workspace add` makes, its issue key held as a pattern.
JJ_ADD_LOCK = re.compile(r"^locked jj shim: locked on add \([A-Z]+-[0-9]+\)$", re.MULTILINE)


def real_binary(name: str) -> Path:
    """The NAME binary itself: the first NAME on PATH that is neither a script (a file that starts with
    `#!`, such as shims/git, shims/jj or a wrapper a Legion pod puts first on PATH) nor a mise shim (a
    link to mise, which reaches the binary only where mise has a version of NAME for the directory),
    else the one `mise which NAME` names when PATH held a mise shim."""
    mise_shim = False
    for d in os.environ["PATH"].split(os.pathsep):
        c = Path(d) / name
        if not (c.is_file() and os.access(c, os.X_OK)):
            continue
        with open(c, "rb") as f:
            if f.read(2) == b"#!":
                continue
        if c.resolve().name == "mise":
            mise_shim = True
            continue
        return c
    if mise_shim:
        found = subprocess.run(["mise", "which", name], capture_output=True, text=True, check=False).stdout.strip()
        if found:
            return Path(found)
    raise unittest.SkipTest(f"no real {name} on PATH")


def real_jj() -> Path:
    """The jj binary itself: the first jj on PATH that is neither a script wrapper (a file that starts
    with `#!`, such as shims/jj or the jj wrapper a Legion pod puts first on PATH) nor a mise shim (a
    link to mise, which reaches the binary only where mise has a jj version for the directory), else
    the one `mise which jj` names. A test that moves HOME needs the binary, not mise's shim."""
    return real_binary("jj")


def real_jj_dir() -> str:
    return str(real_jj().parent)


# The shim appends /usr/bin and /bin to PATH, so a jj there answers every call the tests below
# expect no jj to answer.
SYSTEM_JJ = [p for p in ("/usr/bin/jj", "/bin/jj") if os.path.exists(p)]


def run_bounded(argv: list[str], cwd: Path, env: dict[str, str], stdin: int = subprocess.DEVNULL) -> subprocess.CompletedProcess[str]:
    """argv in a session of its own, so a shim that loops fails the test at the timeout and
    leaves no process behind: the workspace-add path forks a new subshell on every pass.

    The session has no controlling terminal, and stdin is /dev/null unless a case names its own:
    shims/jj reads whether the session has a terminal (INFRA-1538, INFRA-4089), so the terminal of
    whoever runs the suite must not decide a case."""
    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        out, err = proc.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


# What mise's shim does when mise has no jj version for the directory: exec the first jj on PATH
# outside its own directory, which is shims/jj when the shims come first.
HAND_BACK = """#!/bin/bash
own="${BASH_SOURCE[0]%/*}"
IFS=':'
for d in $PATH; do
    [[ "$d" -ef "$own" ]] && continue
    [[ -x "$d/jj" ]] && exec "$d/jj" "$@"
done
echo "hand-back: no jj on PATH" >&2
exit 127
"""


class JjLockShimTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.env = {**os.environ, "PATH": f"{SHIMS}{os.pathsep}{real_jj_dir()}{os.pathsep}{os.environ['PATH']}"}
        self.repo = self.tmp / "main"
        self.repo.mkdir()
        # The first commit names its own author: a machine whose git configuration has no user.* (a CI runner) refuses
        # a commit without one.
        identity = ["-c", "user.name=T", "-c", "user.email=t@example.com"]
        for cmd in (["git", "init", "-q"], ["git", *identity, "commit", "-q", "--allow-empty", "-m", "init"], ["jj", "git", "init", "--colocate"]):
            subprocess.run(cmd, cwd=self.repo, env=self.env, check=True, capture_output=True)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def hand_back_dir(self) -> Path:
        d = self.tmp / "hand-back"
        d.mkdir(exist_ok=True)
        (d / "jj").write_text(HAND_BACK, encoding="utf-8")
        (d / "jj").chmod(0o755)
        return d

    def jj(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return run_bounded(["jj", *args], cwd or self.repo, self.env)

    def worktrees(self):
        out = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=self.repo, env=self.env, capture_output=True, text=True, check=True).stdout
        blocks = [b.splitlines() for b in out.strip().split("\n\n")]
        return {b[0].removeprefix("worktree "): any(line.startswith("locked") for line in b) for b in blocks}

    def test_an_added_workspace_is_locked_and_forget_still_removes_it(self):
        dest = self.tmp / "ws-a"
        self.assertEqual(self.jj("workspace", "add", "../ws-a", "--name", "a").returncode, 0)
        self.assertTrue(self.worktrees()[str(dest)], "the new workspace's git worktree is not locked")
        self.assertEqual(self.jj("workspace", "forget", "a").returncode, 0)
        self.assertNotIn(str(dest), self.worktrees())

    def test_add_through_repository_flag_from_another_directory_is_locked(self):
        result = self.jj("-R", str(self.repo), "workspace", "add", "ws-b", "--name", "b", cwd=self.tmp)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.worktrees()[str(self.tmp / "ws-b")])

    def test_in_an_agent_session_the_git_shims_lock_is_not_reported_as_a_failure(self):
        self.env["OMP_SESSION_ID"] = "test-session"
        result = self.jj("workspace", "add", "../ws-agent", "--name", "agent")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("could NOT be locked", result.stderr)
        self.assertTrue(self.worktrees()[str(self.tmp / "ws-agent")])

    def test_a_failed_add_keeps_jjs_exit_code_and_message(self):
        (self.tmp / "occupied").mkdir()
        (self.tmp / "occupied" / "file").write_text("x", encoding="utf-8")
        result = self.jj("workspace", "add", "../occupied", "--name", "c")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Destination path exists", result.stderr)
        self.assertNotIn(str(self.tmp / "occupied"), self.worktrees())

    def test_other_commands_pass_through_unchanged(self):
        direct = subprocess.run([str(Path(real_jj_dir()) / "jj"), "log", "-r", "@", "--no-graph", "-T", "change_id"], cwd=self.repo, capture_output=True, text=True, check=True).stdout
        self.assertEqual(self.jj("log", "-r", "@", "--no-graph", "-T", "change_id").stdout, direct)

    def test_a_jj_that_hands_the_call_back_is_skipped_for_the_jj_past_it(self):
        direct = subprocess.run([str(Path(real_jj_dir()) / "jj"), "log", "-r", "@", "--no-graph", "-T", "change_id"], cwd=self.repo, capture_output=True, text=True, check=True).stdout
        self.env["PATH"] = os.pathsep.join([str(SHIMS), str(self.hand_back_dir()), real_jj_dir(), os.environ["PATH"]])
        result = self.jj("log", "-r", "@", "--no-graph", "-T", "change_id")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, direct)

    def test_workspace_add_through_a_jj_that_hands_the_call_back_is_locked(self):
        self.env["PATH"] = os.pathsep.join([str(SHIMS), str(self.hand_back_dir()), real_jj_dir(), os.environ["PATH"]])
        result = self.jj("workspace", "add", "../ws-back", "--name", "back")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.worktrees()[str(self.tmp / "ws-back")])

    @unittest.skipIf(SYSTEM_JJ, f"{SYSTEM_JJ} would answer where this test needs no jj")
    def test_when_every_jj_hands_the_call_back_the_shim_fails_instead_of_looping(self):
        hand_back = self.hand_back_dir()
        home = self.tmp / "home"
        home.mkdir()
        # No real jj on PATH, and none past it: no mise configuration under this HOME and no
        # mise.toml in DOTFILES_DIR, so there is no pin to look up.
        env = {**self.no_pinned_install(home), "PATH": os.pathsep.join([str(SHIMS), str(hand_back)])}
        result = run_bounded(["jj", "--version"], self.repo, env)
        self.assertEqual(result.returncode, 127, result.stderr)
        self.assertIn(f"{hand_back / 'jj'} handed the call back", result.stderr)

    @unittest.skipIf(SYSTEM_JJ, f"{SYSTEM_JJ} would answer where this test needs no jj")
    def test_a_marker_from_another_pid_skips_nothing(self):
        # A nested jj (a git hook, `jj util exec -- jj …`) inherits the outer shim's marker under
        # another pid; pid 1 is never the shim. The real jj the marker names is the only jj on
        # PATH, and there is no pinned install past it, so skipping it would leave the call
        # nothing to run.
        real = real_jj()
        direct = subprocess.run([str(real), "log", "-r", "@", "--no-graph", "-T", "change_id"], cwd=self.repo, capture_output=True, text=True, check=True).stdout
        home = self.tmp / "home"
        home.mkdir()
        env = {
            **self.no_pinned_install(home),
            "PATH": os.pathsep.join([str(SHIMS), str(real.parent)]),
            "DOTFILES_JJ_SHIM": f"1 {real}",
        }
        result = run_bounded(["jj", "log", "-r", "@", "--no-graph", "-T", "change_id"], self.repo, env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, direct)

    def no_pinned_install(self, home: Path) -> dict[str, str]:
        """self.env under HOME, with no mise configuration there or in DOTFILES_DIR's checkout: the
        shim's lookup past PATH (shims/tests/test_shim_moved_home.py) has no pin to look up."""
        env = {name: value for name, value in self.env.items() if name not in ("MISE_GLOBAL_CONFIG_FILE", "XDG_CONFIG_HOME")}
        return {**env, "HOME": str(home), "DOTFILES_DIR": str(home / ".dotfiles")}


class JjShimInARepository(BoundedTestCase):
    """shims/jj as a person runs it, started with BoundedTestCase.launch, in a repository under the TMPDIR the shim
    gets, which scripts/omp-session-trailer reads as a throwaway one."""

    def setUp(self):
        super().setUp()
        self.private_home()
        self.config = self.root / "jjconfig.toml"
        self.config.write_text('[user]\nname = "Shim Test"\nemail = "shim-test@example.invalid"\n', encoding="utf-8")
        self.env = {
            **base_environment("JJ_EDITOR", "VISUAL", "EDITOR"),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "PATH": os.pathsep.join([str(SHIMS), real_jj_dir(), os.environ["PATH"]]),
            "JJ_CONFIG": str(self.config),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
        }
        self.repositories = 0

    def jj(self, cwd: Path, *args: str, real: bool = False, extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        """`jj ARGS` in CWD: through the shim, or the real jj when REAL."""
        return self.launch([str(real_jj()) if real else "jj", *args], cwd=cwd, env={**self.env, **(extra or {})})

    def repository(self) -> Path:
        self.repositories += 1
        repository = self.tmpdir / f"repo-{self.repositories}"
        repository.mkdir()
        made = self.jj(repository, "git", "init")
        self.assertEqual(made.returncode, 0, made.stderr)
        return repository

    def description(self, repository: Path, revision: str = "@") -> str:
        result = self.jj(repository, "--ignore-working-copy", "log", "-r", revision, "--no-graph", "-T", "description", real=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def worktree_lock(self, workspace: Path) -> str:
        """The porcelain block git lists for the worktree of WORKSPACE."""
        listed = self.launch(["/usr/bin/git", "-C", str(workspace), "worktree", "list", "--porcelain"], env=self.env)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        blocks = {block.splitlines()[0]: block for block in listed.stdout.strip().split("\n\n")}
        name = f"worktree {os.path.realpath(workspace)}"
        self.assertIn(name, blocks, listed.stdout)
        return blocks[name]

    def real_session_overlay(self) -> Path:
        """The session's attribution overlay where omp/extensions/session-env.ts writes a real session's: under
        ~/.cache, no temporary root, so its trailer stays out of a throwaway repository (scripts/omp-session-trailer)."""
        cache = Path.home() / ".cache"
        cache.mkdir(exist_ok=True)
        directory = Path(tempfile.mkdtemp(prefix="jj-shim-overlay-", dir=cache))
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        overlay = directory / f"omp-attribution-{SESSION}.toml"
        overlay.write_text(f"[templates]\ncommit_trailers = '\"Omp-Session: {SESSION}\"'\n", encoding="utf-8")
        return overlay

    def test_jj_header_marker_is_first_in_the_first_512_bytes(self):
        # The lookup of the real jj passes over a file with this marker in its first 512 bytes, a copy of this shim.
        header = (SHIMS / "jj").read_bytes()[:512].decode("utf-8")
        self.assertTrue(header.startswith("#!/bin/bash\n# jj-lock-shim:"))

    def test_workspace_add_after_global_options_is_locked(self):
        repository = self.repository()
        workspace = self.root / "workspace"
        result = self.jj(repository, "workspace", "--quiet", "add", str(workspace))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(self.worktree_lock(workspace), JJ_ADD_LOCK)

    def test_workspace_add_with_an_attached_name_is_locked_and_its_help_runs(self):
        repository = self.repository()
        workspace = self.root / "named-workspace"
        result = self.jj(repository, "workspace", "add", "--quiet", "--name=w2", str(workspace))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(self.worktree_lock(workspace), JJ_ADD_LOCK)
        helped = self.jj(repository, "workspace", "add", "--help")
        self.assertEqual(helped.returncode, 0, helped.stderr)
        self.assertIn("Usage:", helped.stdout)

    def test_workspace_add_with_a_destination_after_double_dash_is_locked(self):
        repository = self.repository()
        workspace = self.root / "dashed-workspace"
        result = self.jj(repository, "workspace", "add", "--quiet", "--name=x", "--", str(workspace))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(self.worktree_lock(workspace), JJ_ADD_LOCK)

    def test_without_a_real_binary_the_shim_refuses_without_recursing(self):
        result = self.launch([str(SHIMS / "jj"), "status"], cwd=self.root, timeout=10,
                             env={**self.env, "PATH": str(SHIMS), "DOTFILES_DIR": str(self.root / "missing-dotfiles")})
        self.assertEqual(result.returncode, 127, result.stderr)
        self.assertIn("jj shim: no real jj found on PATH", result.stderr)
        self.assertNotIn("recurs", result.stderr.casefold())

    def test_the_alias_decoder_imports_no_module_of_the_checkout(self):
        # shims/jj decodes an alias with `/usr/bin/python3 -I -c`, which imports tomllib. Without -I, `python3 -c` puts
        # the working directory first on sys.path, so a checkout's tomllib.py would run inside the shim. In a checkout
        # that holds one, which writes a marker when imported, an alias call runs and writes none, while the same
        # interpreter without -I imports it there (the control).
        repository = self.repository()
        marker = self.root / "tomllib-imported"
        (repository / "tomllib.py").write_text(
            f"import pathlib\npathlib.Path({str(marker)!r}).write_text('imported')\n", encoding="utf-8")
        configured = self.jj(repository, "config", "set", "--repo", "aliases.shown",
                             '["log", "-r", "@", "--no-graph", "-T", "commit_id"]', real=True)
        self.assertEqual(configured.returncode, 0, configured.stderr)
        result = self.jj(repository, "shown")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(marker.exists(), "the alias decoder imported the checkout's tomllib.py")
        control = self.launch(["/usr/bin/python3", "-c", "import tomllib"], cwd=repository, env=self.env)
        self.assertEqual(control.returncode, 0, control.stderr)
        self.assertTrue(marker.exists(), "python3 -c did not import the checkout's tomllib.py, so the row shows nothing")

    def test_an_attached_repository_option_decides_the_trailer(self):
        # `-R=<repository>` names the throwaway repository the trailer decision is about; read as no repository, the
        # call would keep the session's trailer, since the directory it runs in holds none.
        overlay = self.real_session_overlay()
        repository = self.repository()
        result = self.jj(self.root, f"-R={repository}", "describe", "-m", "clean",
                         extra={"JJ_CONFIG": f"{self.config}{os.pathsep}{overlay}"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.description(repository), "clean\n")

    def test_an_empty_description_under_a_session_overlay_runs_quietly(self):
        # In a throwaway repository the shim runs jj with the trailer template empty: that configuration is jj's to
        # read, and with --quiet an empty description is set with nothing said.
        overlay = self.real_session_overlay()
        repository = self.repository()
        result = self.jj(repository, "--quiet", "describe", "-m", "",
                         extra={"JJ_CONFIG": f"{self.config}{os.pathsep}{overlay}"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")

    def test_a_repository_named_after_the_command_decides_the_trailer(self):
        # A writing command (`jj squash`) names its repository after the command: the trailer decision is that
        # repository's, not the current directory's.
        overlay = self.real_session_overlay()
        repository = self.repository()
        made = self.jj(repository, "commit", "-m", "base")
        self.assertEqual(made.returncode, 0, made.stderr)
        result = self.jj(self.root, "squash", "-R", str(repository), "-m", "clean",
                         extra={"JJ_CONFIG": f"{self.config}{os.pathsep}{overlay}"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.description(repository, "@-"), "clean\n")


if __name__ == "__main__":
    unittest.main()
