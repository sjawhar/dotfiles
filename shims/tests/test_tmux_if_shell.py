#!/usr/bin/env python3
"""shims/tmux and an agent's `if-shell` (INFRA-1538): the one form that starts no shell and makes no
pane reaches tmux unchanged, and every other form stays refused.

What a form does is tmux's own grammar (tmux 3.8's cmd-if-shell.c, arguments.c, cmd-parse.y and
format.c). `if-shell -F` reads its condition as a format, never as a shell command, but a format
starts a shell through `#(…)`, and through a modifier that expands a value or an argument a second
time (E, T, and s, whose arguments format.c expands twice), which can build a `#(` out of text
holding none. So the condition passes only as comparisons of plain variables (`&&:`, `||:`, `==:`,
`!=:`, `!:`, `#{pane_id}`). Each branch is a string that tmux's command parser reads as a command
list when the branch runs, and it passes only when every command of it is send-keys or
display-message, written in words that parser reads as plain text. claude-envoy's Esc from
Dispatch's live view is that form: it checks the pane on the server and writes the key in the same
command queue (packages/claude-envoy/src/session-title.ts in cybermonklabs/legion), and a Claude
Code session carries CLAUDECODE, a marker.

Each command a case starts runs with BoundedTestCase.launch: in a cgroup of its own, and in a
session of its own with no controlling terminal and stdin /dev/null, the session run_without_tty
gives `ssh host <argv>`.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SHIMS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from bounded_launch import BoundedTestCase, write_executable  # noqa: E402
from stdin_cases import SSH_CONNECTION  # noqa: E402

SHIM = SHIMS / "tmux"
SESSION = "01a00000-0000-7000-8000-000000000000"
# The condition claude-envoy's Esc sends, with its pane and server pid filled in.
GUARD = ("#{&&:#{==:#{pid},123},#{&&:#{==:#{pane_id},%3},#{&&:#{==:#{pane_pid},456},"
         "#{&&:#{==:#{pane_in_mode},0},#{==:#{pane_current_command},bun}}}}}")
WRITE = "send-keys -t %3 Escape ; display-message -p -t %3 sent"
REFUSED = "tmux shim: REFUSED in an agent session"


def real_tmux() -> str | None:
    """The first tmux on PATH that is neither this shim nor a mise shim (a link to mise, which finds
    no tmux under a test's HOME): the binary shims/tmux would run."""
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        candidate = Path(entry or ".") / "tmux"
        if not (candidate.is_file() and os.access(candidate, os.X_OK)):
            continue
        if candidate.resolve().name == "mise" or b"tmux-guard-shim" in candidate.read_bytes()[:512]:
            continue
        return str(candidate)
    return None


class TmuxIfShell(BoundedTestCase):
    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.stub: Path
        self.runtime: Path
        self.person: dict[str, str]
        self.agent: dict[str, str]

    def setUp(self) -> None:
        super().setUp()
        self.stub = self.root / "stub"
        # Each argument ends in a NUL, so one holding a newline reads back whole.
        write_executable(self.stub / "tmux", "#!/bin/bash\nprintf '%s\\0' \"$@\"\n")
        # Where shims/tmux puts an agent's run-shell command: a directory of this user's own, mode
        # exactly 0700. A setgid parent passes its bit to mkdir, so chmod sets the mode outright.
        self.runtime = self.root / "run"
        self.runtime.mkdir()
        self.runtime.chmod(0o700)
        self.person = {"PATH": f"{SHIMS}{os.pathsep}{self.stub}{os.pathsep}/usr/bin{os.pathsep}/bin",
                       "HOME": str(self.root), "TMUX_TMPDIR": str(self.root),
                       "XDG_RUNTIME_DIR": str(self.runtime)}
        self.agent = {**self.person, "OMP_SESSION_ID": SESSION}

    def tmux(self, *args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return self.launch([str(SHIM), *args], env=env, timeout=60)

    @staticmethod
    def argv(done: subprocess.CompletedProcess[str]) -> list[str]:
        """The arguments the stub tmux got."""
        return done.stdout.split("\0")[:-1]

    def assert_passes(self, *args: str) -> None:
        for who, env in (("agent", self.agent), ("person", self.person)):
            with self.subTest(who=who, args=args):
                done = self.tmux(*args, env=env)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(self.argv(done), list(args), "tmux did not get the call unchanged")

    def assert_refused(self, *args: str) -> None:
        with self.subTest(args=args):
            done = self.tmux(*args, env=self.agent)
            self.assertEqual(done.returncode, 1, done.stdout)
            self.assertIn(REFUSED, done.stderr)
            self.assertEqual(done.stdout, "", "the refused command reached tmux")
            # The same command from a person's shell is none of this shim's business.
            person = self.tmux(*args, env=self.person)
            self.assertEqual(person.returncode, 0, person.stderr)
            self.assertEqual(self.argv(person), list(args))

    def test_a_format_guarded_write_reaches_tmux_unchanged(self) -> None:
        self.assert_passes("-S", "/tmp/x.sock", "if-shell", "-F", "-t", "%3", GUARD, WRITE)
        self.assert_passes("if", "-F", "#{pane_in_mode}", "display-message -p busy", WRITE)
        self.assert_passes("if-shell", "-bFt%3", GUARD, "send -t %3 -l hello;send -t %3 Enter;display -p sent")
        self.assert_passes("if-shell", "-F", "--", "1", "send-keys -t %3 -N 2 -H 1b")
        self.assert_passes("if-shell", "-F", "#{||:#{!=:#{pane_id},%3},#{!:#{pane_dead}}}", "display -p x")
        # A command after the if-shell is the shim's ordinary business: a later new-window is marked.
        done = self.tmux("if-shell", "-F", "1", "display-message -p x;", "new-window", "-d", env=self.agent)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.argv(done), ["if-shell", "-F", "1", "display-message -p x;", "new-window",
                                           "-e", f"OMP_SESSION_ID={SESSION}", "-e", "AGENT_SHIM_AGENT=1", "-d"])
        # The send-keys flags are read in a loop of the shim's own; the walk over the whole argv
        # must come out of it where it was, so the new-window after it is still marked.
        done = self.tmux("if-shell", "-F", "1", "send-keys -N 2 -l x;", "new-window", "-d", env=self.agent)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.argv(done), ["if-shell", "-F", "1", "send-keys -N 2 -l x;", "new-window",
                                           "-e", f"OMP_SESSION_ID={SESSION}", "-e", "AGENT_SHIM_AGENT=1", "-d"])

    def test_an_agent_known_only_by_ssh_gets_the_same_answer(self) -> None:
        # launch's session has no controlling terminal, so SSH_CONNECTION alone makes this an agent.
        ssh = {**self.person, "SSH_CONNECTION": SSH_CONNECTION}
        self.assertEqual(self.tmux("if-shell", "-F", GUARD, WRITE, env=ssh).returncode, 0)
        refused = self.tmux("if-shell", "-F", "1", "new-window", env=ssh)
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn(REFUSED, refused.stderr)

    def test_a_shell_condition_stays_refused(self) -> None:
        self.assert_refused("if-shell", "true", "display-message -p ok")
        self.assert_refused("if-shell", "-b", "-t", "%3", "true", WRITE)
        self.assert_refused("if", "true", "send-keys x")

    def test_a_branch_that_is_not_send_keys_or_display_message_stays_refused(self) -> None:
        for branch in ("new-window", "new-window -d", "run-shell true", "run -b true", "split-window",
                       "if-shell -F 1 new-window", "if -F 1 send-keys", "set-option -g @x 1",
                       "bind-key X new-window", "send-k x", "kill-pane"):
            self.assert_refused("if-shell", "-F", "1", branch)
            self.assert_refused("if-shell", "-F", "1", WRITE, branch)

    def test_every_name_tmux_reads_as_if_shell_is_judged_the_same(self) -> None:
        # tmux takes any unambiguous prefix of a command's name, and only if-shell starts with `i`.
        for name in ("i", "if", "if-", "if-s", "if-shell"):
            self.assert_passes(name, "-F", GUARD, WRITE)
            self.assert_refused(name, "-F", "1", "new-window")
            self.assert_refused(name, "true", WRITE)

    def test_a_second_command_smuggled_into_a_branch_stays_refused(self) -> None:
        for branch in ("send-keys x ; new-window", "send-keys x;new-window", "display -p ok ;run-shell true",
                       "send-keys x \\; new-window", "send-keys x\nnew-window", "send-keys x ; ; if -F 1 new-window"):
            self.assert_refused("if-shell", "-F", "1", branch)
        # A then-branch that ends the command hands the next word to the shim as a command of its own,
        # which it refuses in its own right.
        self.assert_refused("if-shell", "-F", "1", "send-keys x;", "run-shell", "-C", "new-window")

    def test_a_branch_tmux_would_not_read_as_plain_words_stays_refused(self) -> None:
        # Quotes, an escape, a variable, a tilde, a block, a comment, an assignment (which sets the
        # server's global environment), a directive and a non-pane `%` word.
        for branch in ("send-keys 'x'", 'send-keys "x"', "send-keys \\x", "send-keys $HOME", "send-keys ~",
                       "send-keys {x}", "send-keys x # c", "FOO=1 send-keys x", "%if 1", "send-keys -t %x1 y",
                       "send-keys #{pane_id}", "display-message -p #(touch x)", ""):
            self.assert_refused("if-shell", "-F", "1", branch)

    def test_send_keys_that_runs_a_command_of_its_own_stays_refused(self) -> None:
        # -X runs a copy-mode command, and copy-pipe runs a shell; -K sends a key to a client's key
        # table, which runs its bindings; -M and -c serve those two.
        for branch in ("send-keys -X copy-pipe-and-cancel true", "send-keys -t %3 -X cancel",
                       "send-keys -K -c c C-b", "send-keys -lK x", "send-keys -M"):
            self.assert_refused("if-shell", "-F", "1", branch)

    def test_a_condition_that_could_start_a_shell_stays_refused(self) -> None:
        # `#(` itself, the E and T modifiers, and s, whose arguments format.c expands twice: the
        # first expansion turns `#####{l:(}` into `#(`, and `#{@x}` into an option's `#(…)`.
        for condition in ("#(touch x)", "#{?1,#(touch x),0}", "#{E:@x}", "#{q;E:@x}", "#{T:@x}",
                          "#{==;E:#{@x},1}", "#{s|a|#####{l:(}touch x)|:pane_id}", "#{s|a|#{@x}|:pane_id}",
                          # Refused for its s opener alone: `#{foo}` is a plain variable, and an
                          # agent can set foo to `#(…)` with set-environment.
                          "#{s|a|#{foo}|:pane_id}",
                          "#{s/a/b/:pane_id}", "#{l:x}", "#{@x}", "##{pane_id}", "#{pane_id;}", "#{m:a,b}",
                          "#{S:#{pane_id}}"):
            self.assert_refused("if-shell", "-F", condition, WRITE)

    def test_any_other_form_stays_refused(self) -> None:
        self.assert_refused("if-shell", "-F")
        self.assert_refused("if-shell", "-F", "1")
        self.assert_refused("if-shell;", "-F", "1", WRITE)
        self.assert_refused("if-shell", "-F", "1", WRITE, WRITE, WRITE)
        self.assert_refused("if-shell", "-Fx", "1", WRITE)
        self.assert_refused("if-shell", "-F", "-t", "#{pane_id}", "1", WRITE)
        self.assert_refused("if-shell", "-F", "-t")


@unittest.skipUnless(real_tmux(), "no tmux past shims/tmux on PATH")
class TmuxIfShellServer(BoundedTestCase):
    """The allowed form against a real server: it writes to the pane and answers, and a refused form
    changes nothing there."""

    def __init__(self, methodName: str = "runTest") -> None:
        super().__init__(methodName)
        self.real: str
        self.runtime: Path
        self.socket: str
        self.out: Path
        self.person: dict[str, str]
        self.agent: dict[str, str]
        self.pane: str

    def setUp(self) -> None:
        super().setUp()
        self.real = real_tmux() or ""
        self.runtime = self.root / "run"
        self.runtime.mkdir()
        self.runtime.chmod(0o700)
        # A socket path holds 107 bytes on Linux; a long TMPDIR passes that, and tmux refuses it.
        sockets = self.root
        if len(os.fsencode(self.root / "tmux.sock")) > 100:
            sockets = Path(tempfile.mkdtemp(prefix="tmux-ifs-", dir="/tmp"))
            self.addCleanup(shutil.rmtree, sockets, ignore_errors=True)
        self.socket = str(sockets / "tmux.sock")
        self.out = self.root / "typed"
        self.person = {"PATH": f"{SHIMS}{os.pathsep}{Path(self.real).parent}{os.pathsep}/usr/bin{os.pathsep}/bin",
                       "HOME": str(self.root), "TMUX_TMPDIR": str(self.root),
                       "XDG_RUNTIME_DIR": str(self.runtime), "TERM": "xterm-256color"}
        self.agent = {**self.person, "OMP_SESSION_ID": SESSION}
        started = self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "s0", f"cat > {self.out}",
                            env=self.person)
        self.assertEqual(started.returncode, 0, started.stderr)
        self.addCleanup(self.launch, [self.real, "-S", self.socket, "kill-server"], env=self.person, timeout=60)
        self.pane = self.tmux("display-message", "-p", "-t", "s0", "#{pane_id}", env=self.person).stdout.strip()
        self.assertRegex(self.pane, r"^%[0-9]+$")

    def tmux(self, *args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return self.launch([str(SHIM), "-S", self.socket, *args], env=env, timeout=60)

    def test_the_allowed_form_writes_to_the_pane_and_answers(self) -> None:
        pane = self.pane
        done = self.tmux("if-shell", "-F", "-t", pane, "#{==:#{pane_in_mode},0}",
                         f"send-keys -t {pane} -l hello ; send-keys -t {pane} Enter ; display-message -p -t {pane} sent",
                         env=self.agent)
        self.assertEqual((done.returncode, done.stdout), (0, "sent\n"), done.stderr)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not (self.out.exists() and self.out.read_text() == "hello\n"):
            time.sleep(0.05)
        self.assertEqual(self.out.read_text() if self.out.exists() else None, "hello\n")

    def test_a_refused_form_changes_nothing_on_the_server(self) -> None:
        sentinel = self.root / "ran"
        for args in (("if-shell", "-F", "1", "new-window -d"),
                     ("if-shell", "-F", f"#(touch {sentinel})", "display-message -p x"),
                     ("if-shell", f"touch {sentinel}", "display-message -p x")):
            with self.subTest(args=args):
                done = self.tmux(*args, env=self.agent)
                self.assertEqual(done.returncode, 1, done.stdout)
                self.assertIn(REFUSED, done.stderr)
        windows = self.tmux("list-windows", "-t", "s0", "-F", "#{window_id}", env=self.person)
        self.assertEqual(len(windows.stdout.splitlines()), 1, windows.stdout)
        self.assertFalse(sentinel.exists(), "a refused condition ran a shell")
        # The control: the person's new-window through the same branch does make a window.
        person = self.tmux("if-shell", "-F", "1", "new-window -d", env=self.person)
        self.assertEqual(person.returncode, 0, person.stderr)
        windows = self.tmux("list-windows", "-t", "s0", "-F", "#{window_id}", env=self.person)
        self.assertEqual(len(windows.stdout.splitlines()), 2, windows.stdout)

    def test_a_condition_that_builds_a_job_starts_none_for_an_agent(self) -> None:
        # format.c expands an s modifier's arguments twice: the first expansion turns `#####{l:(}`
        # into `#(`, and the second starts the job. A job ends with the client that asked for it,
        # so each call keeps its client a moment with a run-shell after the if-shell.
        def condition(path: Path) -> tuple[str, ...]:
            return ("if-shell", "-F", f"#{{s|a|#####{{l:(}}touch {path})|:pane_id}}", "display-message -p x",
                    ";", "run-shell", "sleep 2")

        # The control: the person's call starts the job, so this row can see one.
        control = self.root / "person-ran"
        done = self.tmux(*condition(control), env=self.person)
        self.assertEqual(done.returncode, 0, done.stderr)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not control.exists():
            time.sleep(0.05)
        self.assertTrue(control.exists(), "the person's s condition started no job, so the row sees nothing")
        sentinel = self.root / "agent-ran"
        done = self.tmux(*condition(sentinel), env=self.agent)
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn(REFUSED, done.stderr)
        self.assertFalse(sentinel.exists(), "the agent's s condition started a job")


if __name__ == "__main__":
    unittest.main()
