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
# The reason shims/jj gives git for the lock of each worktree `jj workspace add` makes: shims/git's JJ_LOCK_REASON,
# which shims/git compares exactly before it lets an agent's `git worktree remove` past such a lock.
JJ_LOCK_REASON = re.search(r'^JJ_LOCK_REASON="([^"]+)"$', (SHIMS / "git").read_text(encoding="utf-8"), re.MULTILINE).group(1)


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
    """shims/jj in scratch repositories, each command started with BoundedTestCase.launch."""

    session = SESSION

    def setUp(self) -> None:
        super().setUp()
        self.private_home()
        self.config = self.root / "jjconfig.toml"
        self.config.write_text("[user]\nname = \"Leak Test\"\nemail = \"leak-test@example.invalid\"\n", encoding="utf-8")
        self.person = {
            **base_environment("JJ_EDITOR", "VISUAL", "EDITOR"),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "TMPDIR": str(self.tmpdir),
            "PATH": f"{SHIMS}{os.pathsep}{os.environ['PATH']}",
            "JJ_CONFIG": str(self.config),
            # One commit timestamp, so a snapshot of the same working copy gives the same commit ids anywhere.
            "JJ_TIMESTAMP": "2026-01-01T00:00:00+00:00",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
        }
        self.agent = {**self.person, "OMP_SESSION_ID": self.session}
        self.jj_binary = real_jj()
        self.repositories = 0

    def environment(self, agent: bool, **extra: str) -> dict[str, str]:
        """The test's agent or person environment (self.agent, self.person) with EXTRA."""
        return {**(self.agent if agent else self.person), **extra}

    def jj(self, repository: Path, *arguments: str, agent: bool, real: bool = False, input: str | bytes | None = None,
           extra: dict[str, str] | None = None, text: bool = True) -> subprocess.CompletedProcess[str]:
        return self.launch(
            [self.jj_binary if real else "jj", *arguments],
            cwd=repository,
            env=self.environment(agent, **(extra or {})),
            input=input,
            text=text,
        )

    def repository(self, agent: bool) -> Path:
        self.repositories += 1
        # Under the TMPDIR the shim gets, so scripts/omp-session-trailer reads it as a throwaway repository whatever
        # TMPDIR this test runs under.
        repository = self.tmpdir / f"repo-{self.repositories}"
        repository.mkdir()
        initialized = self.jj(repository, "git", "init", agent=agent)
        self.assertEqual(initialized.returncode, 0, initialized.stderr)
        return repository

    def description(self, repository: Path, agent: bool, revision: str = "@") -> str:
        result = self.jj(repository, "--ignore-working-copy", "log", "-r", revision, "--no-graph", "-T", "description", agent=agent, real=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def real_session_overlay(self) -> Path:
        """The session's attribution overlay where omp/extensions/session-env.ts writes a real session's: under
        ~/.cache, no temporary root, so its trailer stays out of a throwaway repository (scripts/omp-session-trailer).
        An overlay under a temporary root is a session the test made itself, whose trailer stays."""
        cache = Path.home() / ".cache"
        cache.mkdir(exist_ok=True)
        directory = Path(tempfile.mkdtemp(prefix="jj-shim-overlay-", dir=cache))
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        overlay = directory / f"omp-attribution-{self.session}.toml"
        overlay.write_text(f"[templates]\ncommit_trailers = '\"Omp-Session: {self.session}\"'\n", encoding="utf-8")
        return overlay

    def test_jj_header_marker_is_first_in_the_first_512_bytes(self) -> None:
        header = (SHIMS / "jj").read_bytes()[:512].decode("utf-8")
        self.assertTrue(header.startswith("#!/bin/bash\n# jj-lock-shim:"))

    def test_jj_locks_workspace_add_after_global_options(self) -> None:
        repository = self.repository(False)
        workspace = self.root / "workspace"
        result = self.jj(repository, "workspace", "--quiet", "add", str(workspace), agent=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        listed = self.launch(["/usr/bin/git", "-C", str(workspace), "worktree", "list", "--porcelain"], env=self.person)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn(f"locked {JJ_LOCK_REASON}\n", listed.stdout)

    def test_jj_workspace_add_with_an_attached_name_and_help(self) -> None:
        repository = self.repository(False)
        workspace = self.root / "named-workspace"
        result = self.jj(repository, "workspace", "add", "--quiet", "--name=w2", str(workspace), agent=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        listed = self.launch(["/usr/bin/git", "-C", str(workspace), "worktree", "list", "--porcelain"], env=self.person)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn(f"locked {JJ_LOCK_REASON}\n", listed.stdout)
        helped = self.jj(repository, "workspace", "add", "--help", agent=False)
        self.assertEqual(helped.returncode, 0, helped.stderr)
        self.assertIn("Usage:", helped.stdout)

    def test_jj_locks_workspace_add_with_a_destination_after_double_dash(self) -> None:
        repository = self.repository(False)
        workspace = self.root / "dashed-workspace"
        result = self.jj(repository, "workspace", "add", "--quiet", "--name=x", "--", str(workspace), agent=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        listed = self.launch(["/usr/bin/git", "-C", str(workspace), "worktree", "list", "--porcelain"], env=self.person)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        blocks = {block.splitlines()[0]: block for block in listed.stdout.strip().split("\n\n")}
        entry = blocks.get(f"worktree {os.path.realpath(workspace)}", "")
        self.assertIn(f"locked {JJ_LOCK_REASON}", entry.splitlines(), listed.stdout)

    def test_jj_alias_decoder_imports_no_module_of_the_checkout(self) -> None:
        # shims/jj decodes an alias with `/usr/bin/python3 -I -c`, which imports tomllib. Without -I, `python3 -c` puts
        # the working directory first on sys.path, so a checkout's tomllib.py would run inside the shim. In a checkout
        # that holds one, which writes a marker when imported, an alias call runs and writes none, while the same
        # interpreter without -I imports it there (the control).
        repository = self.repository(False)
        marker = self.root / "tomllib-imported"
        (repository / "tomllib.py").write_text(
            f"import pathlib\npathlib.Path({str(marker)!r}).write_text('imported')\n", encoding="utf-8")
        configured = self.jj(repository, "config", "set", "--repo", "aliases.shown",
                             '["log", "-r", "@", "--no-graph", "-T", "commit_id"]', agent=False, real=True)
        self.assertEqual(configured.returncode, 0, configured.stderr)
        result = self.jj(repository, "shown", agent=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(marker.exists(), "the alias decoder imported the checkout's tomllib.py")
        control = self.launch(["/usr/bin/python3", "-c", "import tomllib"], cwd=repository, env=self.environment(False))
        self.assertEqual(control.returncode, 0, control.stderr)
        self.assertTrue(marker.exists(), "python3 -c did not import the checkout's tomllib.py, so the row shows nothing")

    def test_jj_message_uses_an_attached_repository_for_trailer_decisions(self) -> None:
        overlay = self.real_session_overlay()
        repository = self.repository(False)
        result = self.jj(
            self.root,
            f"-R={repository}",
            "describe",
            "-m",
            "clean",
            agent=False,
            extra={"JJ_CONFIG": f"{self.config}{os.pathsep}{overlay}"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.description(repository, False), "clean\n")

    def test_jj_message_accepts_an_empty_description_with_session_trailer_overlay(self) -> None:
        overlay = self.real_session_overlay()
        repository = self.repository(False)
        result = self.jj(
            repository,
            "--quiet",
            "describe",
            "-m",
            "",
            agent=False,
            extra={"JJ_CONFIG": f"{self.config}{os.pathsep}{overlay}"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")

    def test_jj_message_reads_a_repository_after_the_command_for_trailer_decisions(self) -> None:
        # A writing command the shim does not check (`jj squash`) names its repository after the command: the trailer
        # decision is that repository's, not the current directory's.
        overlay = self.real_session_overlay()
        repository = self.repository(False)
        made = self.jj(repository, "commit", "-m", "base", agent=False)
        self.assertEqual(made.returncode, 0, made.stderr)
        result = self.jj(
            self.root,
            "squash",
            "-R",
            str(repository),
            "-m",
            "clean",
            agent=False,
            extra={"JJ_CONFIG": f"{self.config}{os.pathsep}{overlay}"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.description(repository, False, "@-"), "clean\n")


if __name__ == "__main__":
    unittest.main()
